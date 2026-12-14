"""The MCP source, against a real MCP server on a loopback port.

A mock of the client would only prove that this module agrees with the mock.
The SDK's own server is cheap to start, so the tests go through the actual
handshake, headers and result encoding, and nothing leaves the machine.
"""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
import zipfile

import anyio
import pytest
import uvicorn
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from starlette.responses import PlainTextResponse

from jobpipe import db, doctor, ingest, llm, portable
from jobpipe.config import Config
from jobpipe.sources import mcp as source
from jobpipe.sources.base import SourceError

TOKEN = "tok-SECRET-1234567890"
BOARD = "https://board.example/jobs"

LISTING = """# Open roles

[Backend Engineer](/jobs/12) - Acme, Berlin
[Data Engineer](https://board.example/jobs/13?ref=a&amp;b=2) - Acme, Remote.
"""


class Server:
    """What the fake server saw, and how it should behave."""

    def __init__(self):
        self.url = ""
        self.calls: list[tuple[str, str]] = []
        self.authorization: list[str | None] = []
        self.reject = 0            # answer every request with this status
        self.legacy = False        # refuse the 2026 discovery request
        self.run_states: list[str] = []     # what get-actor-run says, in order
        self.rows: list[dict] = []          # the run's dataset
        self.page_max = 1000                # rows a page holds before it is too big
        self.answers: dict[str, str] = {}   # what `canned` returns per target


def build_tools(state: Server) -> MCPServer:
    server = MCPServer("fake-scraper")

    @server.tool(description="Returns job records")
    def records(url: str) -> dict:
        state.calls.append(("records", url))
        if "broken" in url:
            raise ToolError(f"could not load {url} with {TOKEN}")
        return {"jobs": [{
            "jobTitle": f"Engineer at {url}", "companyName": "Acme GmbH",
            "jobUrl": "/jobs/1?x=1", "location": {"city": "Berlin"},
            "jobDescription": "<p>Build &amp; run</p>", "datePosted": "2026-12-01",
        }]}

    def actor_run(status: str) -> dict:
        return {"runId": "run1", "actorId": "a", "status": status,
                "storages": {"datasets": {"default": {"id": "d1"}}},
                "summary": "", "nextStep": ""}

    @server.tool(name="user--actor", description="Starts a run, the way Apify does")
    def actor(keyword: str) -> dict:
        state.calls.append(("actor", keyword))
        return actor_run("RUNNING")

    @server.tool(name="get-actor-run", description="Run status")
    def get_run(runId: str, waitSecs: int = 30) -> dict:
        state.calls.append(("get-actor-run", runId))
        return actor_run(state.run_states.pop(0) if state.run_states else "RUNNING")

    @server.tool(name="abort-actor-run", description="Stop a run")
    def abort_run(runId: str) -> dict:
        state.calls.append(("abort", runId))
        return actor_run("ABORTED")

    @server.tool(name="get-dataset-items", description="Rows of a run")
    def items(runId: str, limit: int = 20, offset: int = 0) -> dict:
        state.calls.append(("items", f"{offset}+{limit}"))
        if limit > state.page_max:
            raise ToolError("This page is over the 262144-byte response limit")
        return {"datasetId": "d1", "items": state.rows[offset:offset + limit]}

    @server.tool(description="Returns a page as text")
    def page(url: str) -> str:
        state.calls.append(("page", url))
        return LISTING

    @server.tool(description="Returns a page beside its HTTP status")
    def page_with_status(url: str, format: str = "markdown") -> dict:
        state.calls.append(("page_with_status", url))
        status = 403 if "blocked" in url else 200
        return {"content": LISTING, "status_code": status, "content_type": "text/html"}

    @server.tool(name="apify--web-fetch", description="Returns a page the way Apify does")
    def web_fetch(method: str, path: str, query: dict) -> dict:
        state.calls.append(("apify", query["url"]))
        body = {
            "url": query["url"], "fetch": {"httpStatusCode": 200},
            "metadata": {"title": "Jobs", "author": "Board", "canonicalUrl": query["url"]},
            "markdown": LISTING,
        }
        return {"method": method, "path": path, "status": 200, "body": json.dumps(body)}

    @server.tool(description="No arguments")
    def latest() -> list[dict]:
        state.calls.append(("latest", ""))
        return [
            {"title": "One", "company": "A", "url": "https://a.example/1"},
            {"title": "Two", "company": "B", "url": "https://b.example/2"},
        ]

    @server.tool(description="Returns whatever the test put there, as JSON text")
    def canned(url: str) -> str:
        return state.answers[url]

    @server.tool(description="Slow")
    async def slow(url: str) -> str:
        await anyio.sleep(3)
        return "late"

    @server.tool(description="Nothing found")
    def empty(url: str) -> dict:
        return {"jobs": []}

    return server


@pytest.fixture(scope="module")
def running():
    state = Server()
    inner = build_tools(state).streamable_http_app()

    async def app(scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode(): v.decode() for k, v in scope["headers"]}
            state.authorization.append(headers.get("authorization"))
            if state.reject:
                response = PlainTextResponse(f"no: {TOKEN}", status_code=state.reject)
                return await response(scope, receive, send)
            if state.legacy and headers.get("mcp-method") == "server/discover":
                return await PlainTextResponse("?", status_code=400)(scope, receive, send)
        await inner(scope, receive, send)

    # Bound here rather than by uvicorn, so the port is known and never raced for.
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    state.url = f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"
    server = uvicorn.Server(uvicorn.Config(
        app, log_level="critical", lifespan="on", timeout_graceful_shutdown=1
    ))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started
    yield state
    server.should_exit = True
    thread.join(timeout=10)
    listener.close()
    assert not thread.is_alive()


@pytest.fixture
def server(running, monkeypatch):
    for provider in source.PROVIDERS.values():
        monkeypatch.delenv(provider["env"], raising=False)
    running.calls.clear()
    running.authorization.clear()
    running.reject, running.legacy = 0, False
    running.answers = {}
    return running


def block(server, tool="records", **changes) -> dict:
    return {"enabled": True, "provider": "custom", "url": server.url, "token": TOKEN,
            "tool": tool, "targets": [BOARD], **changes}


def never(text):
    raise AssertionError("the model must not be used here")


# --- connecting -----------------------------------------------------------


def test_listing_tools_calls_none_of_them(server):
    tools = {t["name"]: t for t in source.test_connection(block(server))["tools"]}
    assert tools["records"] == {
        "name": "records", "description": "Returns job records", "required": ["url"],
    }
    assert tools["latest"]["required"] == []
    assert server.calls == []


def test_a_connection_can_be_tested_before_a_tool_is_chosen(server):
    bare = {"provider": "custom", "url": server.url, "enabled": False}
    assert source.test_connection(bare)["tools"]
    assert set(server.authorization) == {None}


@pytest.mark.parametrize("legacy", [False, True])
def test_the_token_goes_out_as_a_bearer_header(server, legacy):
    """Both protocol generations: most hosted servers still speak the older."""
    server.legacy = legacy
    assert source.fetch(block(server), never)
    assert set(server.authorization) == {f"Bearer {TOKEN}"}


def test_the_token_can_come_from_the_environment(server, monkeypatch):
    monkeypatch.setenv("JOBPIPE_MCP_TOKEN", "from-env")
    source.test_connection(block(server, token=""))
    assert set(server.authorization) == {"Bearer from-env"}


def test_a_providers_key_is_not_sent_to_another_address(server, monkeypatch):
    """Otherwise a changed URL is all it takes to collect the key."""
    monkeypatch.setenv("APIFY_TOKEN", TOKEN)
    with pytest.raises(SourceError, match="only sent to mcp.apify.com") as caught:
        source.test_connection(block(server, provider="apify", token=""))
    assert TOKEN not in str(caught.value)
    assert server.authorization == []


def test_it_works_from_inside_a_running_event_loop(server):
    async def main():
        return source.fetch(block(server), never)

    assert len(anyio.run(main)) == 1


# --- records --------------------------------------------------------------


def test_job_records_are_mapped_without_a_model(server):
    (job,) = source.fetch(block(server), never)
    assert (job.source, job.company, job.location) == ("mcp", "Acme GmbH", "Berlin")
    assert job.title == f"Engineer at {BOARD}"
    assert job.url == "https://board.example/jobs/1?x=1"
    assert job.description == "Build & run"
    assert job.posted_at.startswith("2026-12-01")


def test_one_call_per_target(server):
    targets = [f"{BOARD}/{n}" for n in range(3)]
    assert len(source.fetch(block(server, targets=targets), never)) == 3
    assert [url for _, url in server.calls] == targets


def test_a_tool_that_takes_no_target_is_called_once(server):
    jobs = source.fetch(block(server, "latest", targets=[], arguments="{}"), never)
    assert [job.title for job in jobs] == ["One", "Two"]
    assert len(server.calls) == 1


def test_an_empty_result_is_no_jobs_rather_than_an_error(server):
    assert source.fetch(block(server, "empty"), never) == []


def test_an_empty_side_list_does_not_hide_the_page():
    assert source._found_nothing({"items": [], "total": 0})
    assert not source._found_nothing({"items": [], "content": LISTING})


def test_search_results_are_not_mistaken_for_jobs():
    hit = {"title": "Jobs in Berlin", "url": "https://s.example", "description": "x", "position": 1}
    assert source._records([hit]) == []
    assert source._records({"data": [{**hit, "company": "Acme"}]})


@pytest.mark.parametrize("value, expected", [
    ("2026-12-01T10:00:00Z", "2026-12-01"), ("01.12.2026", "2026-12-01"),
    (1796083200, "2026-12-01"), (1796083200000, "2026-12-01"),
    ("3 days ago", None), (None, None), (True, None), ("", None),
])
def test_only_real_dates_are_kept(value, expected):
    got = source._posted_at(value)
    assert got is None if expected is None else got.startswith(expected)


# --- page text ------------------------------------------------------------


def reader(*urls):
    seen = []

    def extract(text):
        seen.append(text)
        return [{"title": f"Job {n}", "company": "Acme", "url": url}
                for n, url in enumerate(urls)]

    extract.seen = seen
    return extract


@pytest.mark.parametrize("tool, extra", [
    ("page", {}), ("page_with_status", {}),
    ("apify--web-fetch", {"arguments": source.PROVIDERS["apify"]["arguments"]}),
])
def test_a_page_goes_to_the_model_as_readable_text(server, tool, extra):
    extract = reader("/jobs/12", "https://board.example/jobs/13?ref=a&b=2")
    jobs = source.fetch(block(server, tool, **extra), extract)
    assert [job.url for job in jobs] == [
        "https://board.example/jobs/12", "https://board.example/jobs/13?ref=a&b=2",
    ]
    assert LISTING.strip() in extract.seen[0]


@pytest.mark.parametrize("invented", [
    "https://board.example/jobs/99",       # not there at all
    "https://board.example/jobs/1",        # the start of a real one
    "https://evil.example/jobs/12",        # a real path on another host
    "javascript:alert(1)", "", "jobs",
])
def test_a_link_that_is_not_on_the_page_is_dropped(server, invented):
    jobs = source.fetch(block(server, "page"), reader("/jobs/12", invented))
    assert [job.url for job in jobs] == ["https://board.example/jobs/12"]


def test_nothing_but_invented_links_is_an_error(server):
    with pytest.raises(SourceError, match="none with a link that is on the page"):
        source.fetch(block(server, "page"), reader("https://board.example/jobs/99"))


def test_links_are_read_with_their_punctuation_off():
    page = ("See https://a.example/x_(y). And (https://a.example/z), "
            "<a href='c/d'>d</a> [e](https://a.example/e)[f](/f) Apply: /bare")
    links = source._links_on(page, "https://a.example/list/")
    for expected in ("x_(y)", "z", "list/c/d", "e", "f", "bare"):
        assert f"https://a.example/{expected}" in links


def test_a_blocked_page_is_not_handed_to_the_model(server):
    with pytest.raises(SourceError, match="HTTP 403"):
        source.fetch(block(server, "page_with_status", targets=[BOARD + "/blocked"]), never)


def test_page_text_without_a_model_says_so(server):
    with pytest.raises(SourceError, match="no model"):
        source.fetch(block(server, "page"))


def test_a_long_page_is_read_in_pieces_that_lose_nothing():
    page = "\n".join(f"line {n}" for n in range(9000))
    chunks = source._chunks(page)
    assert len(chunks) > 1 and max(map(len, chunks)) <= source.CHUNK_CHARS
    assert all(any(line in c.splitlines() for c in chunks) for line in page.splitlines())


# --- failures -------------------------------------------------------------


def test_one_failing_target_does_not_lose_the_others(server):
    targets = [f"{BOARD}/a", f"{BOARD}/broken", f"{BOARD}/c"]
    errors = []
    assert len(source.fetch(block(server, targets=targets), never, errors=errors)) == 2
    assert len(errors) == 1 and "/broken" in errors[0]


def test_a_tool_error_is_reported_without_the_token(server):
    with pytest.raises(SourceError, match="records failed") as caught:
        source.fetch(block(server, targets=[f"{BOARD}/broken"]), never)
    assert "could not load" in str(caught.value)
    assert TOKEN not in str(caught.value)


def test_a_silent_server_times_out(server, monkeypatch):
    monkeypatch.setattr(source, "CALL_TIMEOUT", 0.6)
    started = time.monotonic()
    with pytest.raises(SourceError, match="did not answer within 0.6s"):
        source.fetch(block(server, "slow"), never)
    assert time.monotonic() - started < 2.5


def test_a_refused_token_stops_after_the_first_target(server):
    server.reject = 401
    with pytest.raises(SourceError, match="refused the token") as caught:
        source.fetch(block(server, targets=[BOARD, BOARD + "/2"]), never)
    assert "1 more target" in str(caught.value)
    assert TOKEN not in str(caught.value)


def test_an_unreachable_server_is_a_readable_error():
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{free.getsockname()[1]}/mcp?key={TOKEN}"
        with pytest.raises(SourceError, match="127.0.0.1 failed") as caught:
            source.test_connection({"provider": "custom", "url": url})
    assert TOKEN not in str(caught.value)


@pytest.mark.parametrize("changes, message", [
    ({"url": "http://scraper.example/mcp"}, "refusing http://"),
    ({"url": "http://localhost.evil.example/mcp"}, "refusing http://"),
    ({"url": "file:///etc/passwd"}, "must start with https"),
    ({"url": f"https://user:{TOKEN}@x.example/"}, "contains a login"),
    ({"url": ""}, "needs a `url:`"),
    ({"provider": "nope"}, "unknown provider"),
    ({"token": "two words"}, "no token has"),
    ({"tool": ""}, "tool"),
    ({"targets": []}, "targets"),
    ({"arguments": "{nope"}, "not valid JSON"),
    ({"arguments": "[]"}, "JSON object"),
    ({"arguments": '{"url": "https://x.example"}'}, "{target}"),
])
def test_a_bad_block_is_refused_before_connecting(server, changes, message):
    with pytest.raises(SourceError, match=message.replace("{", r"\{")) as caught:
        source.fetch(block(server, **changes), never)
    assert TOKEN not in str(caught.value)
    assert server.authorization == []


def test_a_switched_off_block_does_nothing(server):
    assert source.fetch(block(server, enabled=False), never) == []
    assert source.fetch({}, never) == []
    assert server.authorization == []


# --- the token stays out of sight -----------------------------------------


def test_the_token_never_reaches_a_log(server, caplog):
    """The HTTP client logs full URLs at INFO, the level the CLI runs at."""
    key = "key-in-the-url-987654"
    caplog.set_level(logging.DEBUG)
    source.fetch(block(server, url=f"{server.url}?key={key}"), never)
    server.reject = 500
    with pytest.raises(SourceError) as caught:
        source.fetch(block(server, url=f"{server.url}?key={key}"), never)
    for text in (caplog.text, str(caught.value)):
        assert TOKEN not in text and key not in text


def test_the_token_is_not_in_a_repr(server):
    assert TOKEN not in repr(source._server(block(server, url=f"{server.url}?key={TOKEN}")))


def test_other_logging_is_left_alone(server, caplog):
    source.test_connection(block(server))
    caplog.set_level(logging.DEBUG)
    logging.getLogger("httpx2").info("someone else's request")
    assert "someone else's request" in caplog.text


# --- arguments ------------------------------------------------------------


def test_a_target_cannot_break_out_of_the_arguments(server):
    target = 'https://x.example/"}, "evil": {"'
    source.fetch(block(server, targets=[target]), never)
    assert server.calls == [("records", target)]


def test_arguments_can_be_a_yaml_mapping():
    plan = source._plan({"tool": "t", "arguments": {"a": ["{target}"]}, "targets": "x\n\ny"})
    assert plan.targets == ["x", "y"]
    assert source._substitute(plan.arguments, "x") == {"a": ["x"]}


def test_a_hosted_provider_needs_only_a_token_and_targets(monkeypatch):
    provider = "apify"
    info = source.PROVIDERS[provider]
    minimal = {"provider": provider, "targets": [BOARD]}
    monkeypatch.delenv(info["env"], raising=False)
    with pytest.raises(SourceError, match=info["env"]):
        source.check_config(minimal)
    monkeypatch.setenv(info["env"], TOKEN)
    assert info["tool"] in source.check_config(minimal)


# --- the rest of the pipeline ---------------------------------------------


class Backend:
    def __init__(self):
        self.prompts = []

    def complete(self, system, prompt, model_cls):
        self.prompts.append((system, prompt))
        return model_cls(jobs=[{"title": "Backend Engineer", "url": "/jobs/12"},
                               {"title": "Made up", "url": "/jobs/99"}])


def run_ingest(config, tmp_path):
    conn = db.connect(tmp_path / "t.db")
    try:
        return ingest.run(config, conn)
    finally:
        conn.close()


def test_ingest_reads_a_page_with_the_configured_model(server, tmp_path, monkeypatch):
    backend, built = Backend(), []
    monkeypatch.setattr(llm, "build", lambda config: built.append(config) or backend)
    config = Config(sources={"mcp": block(server, "page", targets=[BOARD, BOARD + "/2"])})
    report = run_ingest(config, tmp_path)
    assert (report.errors, report.inserted) == ([], 1)
    assert len(built) == 1 and len(backend.prompts) == 2
    system, prompt = backend.prompts[0]
    assert "untrusted" in system and "Backend Engineer" in prompt


def test_ingest_starts_no_model_for_records(server, tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "build", never)
    report = run_ingest(Config(sources={"mcp": block(server)}), tmp_path)
    assert (report.errors, report.inserted) == ([], 1)


def test_a_missing_model_is_reported_once_and_stops_the_spending(server, tmp_path, monkeypatch):
    def build(config):
        raise llm.LLMError("claude is not on PATH")

    monkeypatch.setattr(llm, "build", build)
    config = Config(sources={"mcp": block(server, "page", targets=[BOARD, BOARD + "/2"])})
    report = run_ingest(config, tmp_path)
    assert len(report.errors) == 1 and "not on PATH" in report.errors[0]
    assert len(server.calls) == 1


def test_a_failing_mcp_source_does_not_stop_ingest(tmp_path, monkeypatch):
    job = ingest.Job(source="lever", source_id="1", company="B", title="T", url="u")
    monkeypatch.setattr(ingest.lever, "fetch", lambda site: [job])
    config = Config(sources={"lever": ["b"], "mcp": {"provider": "custom"}})
    report = run_ingest(config, tmp_path)
    assert report.inserted == 1
    assert len(report.errors) == 1 and report.errors[0].startswith("mcp: ")


def test_enabled_with_no_targets_is_a_visible_error(server, tmp_path):
    report = run_ingest(Config(sources={"mcp": block(server, targets=[])}), tmp_path)
    assert any("mcp" in e and "targets" in e for e in report.errors)
    assert not any("no sources configured" in e for e in report.errors)


def test_a_switched_off_block_is_not_a_configured_source(server, tmp_path):
    report = run_ingest(Config(sources={"mcp": block(server, enabled=False)}), tmp_path)
    assert any("no sources configured" in e for e in report.errors)


@pytest.mark.parametrize("changes, status", [
    ({}, doctor.OK), ({"targets": []}, doctor.FAIL), ({"enabled": False}, doctor.WARN),
])
def test_doctor_reports_the_block_without_connecting(server, changes, status):
    checks = doctor.check_sources(Config(sources={"mcp": block(server, **changes)}))
    (found,) = [check for check in checks if check[1] == "mcp"]
    assert found[0] == status
    assert TOKEN not in found[2]
    assert server.authorization == []


def test_doctor_catches_a_block_at_the_top_level():
    checks = doctor.check_misplaced(Config(raw={"mcp": {"enabled": True}}))
    assert checks and checks[0][0] == doctor.FAIL


def test_an_exported_setup_says_that_it_holds_keys(tmp_path, monkeypatch):
    """config.yaml travels whole, so the MCP token does, as Adzuna's key does."""
    monkeypatch.chdir(tmp_path)
    text = f"sources:\n  adzuna: {{app_key: az}}\n  mcp: {{token: {TOKEN}}}\n"
    (tmp_path / "config.yaml").write_text(text, encoding="utf-8")
    archive, _ = portable.export(Config(path="config.yaml", db_path="none.db"), "out.zip")
    with zipfile.ZipFile(archive) as bundle:
        assert bundle.read("config.yaml").decode() == text
        assert "MCP token" in bundle.read("WHERE-THIS-CAME-FROM.txt").decode()


# --- text that cannot be stored -------------------------------------------


def canned(server, *answers, **changes) -> dict:
    """A block whose targets return these values, one each."""
    targets = [f"{BOARD}/{n}" for n in range(len(answers))]
    # json.dumps escapes non-ASCII, so a lone surrogate survives the trip.
    server.answers = {t: json.dumps(a) for t, a in zip(targets, answers)}
    return block(server, "canned", targets=targets, **changes)


def strings(value):
    if isinstance(value, dict):
        return [s for pair in value.items() for item in pair for s in strings(item)]
    if isinstance(value, list):
        return [s for item in value for s in strings(item)]
    return [value] if isinstance(value, str) else []


def test_broken_unicode_in_a_posting_does_not_lose_the_run(server, tmp_path):
    record = {"title": "Dev \ud83d\ude00", "company": "Acme \ud83d", "url": "/1",
              "description": "great \ud83d\x00", "extra\udc00": ["\udfff"]}
    config = Config(sources={"mcp": canned(server, [record])})
    report = run_ingest(config, tmp_path)
    assert (report.errors, report.inserted) == ([], 1)
    (job,) = source.fetch(config.mcp, never)
    assert (job.title, job.company, job.description) == ("Dev \U0001f600", "Acme", "great")
    for text in strings(job.raw):
        text.encode("utf-8")
        assert "\x00" not in text


def test_broken_unicode_from_the_model_is_cleaned_too(server):
    def extract(text):
        text.encode("utf-8")
        return [{"title": "Dev \ud83d", "company": "Acme", "url": "/jobs/12"}]

    (job,) = source.fetch(block(server, "page"), extract)
    assert job.title == "Dev"


def test_a_bug_in_the_source_does_not_lose_the_run(server, tmp_path, monkeypatch):
    def explode(*args, **kwargs):
        raise OverflowError(f"bad {TOKEN} at {server.url}?key=abcdefgh123")

    monkeypatch.setattr(source, "fetch", explode)
    job = ingest.Job(source="lever", source_id="1", company="B", title="T", url="u")
    monkeypatch.setattr(ingest.lever, "fetch", lambda site: [job])
    changed = block(server, url=f"{server.url}?key=abcdefgh123")
    report = run_ingest(Config(sources={"lever": ["b"], "mcp": changed}), tmp_path)
    assert report.inserted == 1
    (error,) = report.errors
    assert "OverflowError" in error and TOKEN not in error and "abcdefgh123" not in error


def test_an_unreadable_answer_fails_only_its_own_target(server, monkeypatch):
    real = source._read

    def read(payloads, target, *rest):
        if target.endswith("/0"):
            raise RecursionError("too deep")
        return real(payloads, target, *rest)

    monkeypatch.setattr(source, "_read", read)
    good = [{"title": "T", "company": "C", "url": "/x"}]
    errors = []
    assert len(source.fetch(canned(server, good, good), never, errors=errors)) == 1
    assert len(errors) == 1


# --- on or off ------------------------------------------------------------


@pytest.mark.parametrize("value", ["n", "N", "no", "Off", "FALSE", "0", " ", "", None, False, 0])
def test_what_counts_as_off(value):
    assert not source.is_enabled({"enabled": value, "targets": ["x"]})


@pytest.mark.parametrize("changes", [{}, {"enabled": True}, {"enabled": "yes"}, {"enabled": 1}])
def test_what_counts_as_on(changes):
    assert source.is_enabled({"targets": ["x"], **changes})


# --- postings without an employer -----------------------------------------


def unnamed(url):
    return [{"jobTitle": "Software Engineer", "url": url}]


def test_unnamed_employers_are_not_merged(server, tmp_path):
    config = Config(sources={"mcp": canned(
        server, unnamed("https://careers.acme.example/1"), unnamed("https://other.example/jobs/2"),
    )})
    assert run_ingest(config, tmp_path).inserted == 2


@pytest.mark.parametrize("url, company", [
    # A board's address names the employer in the path, so that much is kept...
    ("https://jobs.lever.co/acme/1a2b", "unknown (jobs.lever.co/acme)"),
    ("https://job-boards.greenhouse.io/acme/jobs/7?gh_src=x", "unknown (job-boards.greenhouse.io/acme)"),
    # ...or in the host, as a company's own site does.
    ("https://acme.recruitee.com/o/dev", "unknown (acme.recruitee.com)"),
    ("https://careers.acme.example/de/jobs/7", "unknown (careers.acme.example)"),
    # Anywhere else two postings may be two employers. Tracking is not identity.
    ("https://www.board.example/jobs/12?utm_source=a&ref=b", "unknown (board.example/jobs/12)"),
    ("https://board.example/view?jk=ab&trackingId=9", "unknown (board.example/view?jk=ab)"),
    ("https://board.example/v2/jobs?id=1&utm_source=a", "unknown (board.example/v2/jobs?id=1)"),
    ("https://board.example/v2/jobs?id=2&ref=b", "unknown (board.example/v2/jobs?id=2)"),
])
def test_an_unnamed_employer_is_labelled_by_its_link(url, company):
    """"unknown" stays in front: an address is not a verified company name."""
    assert source._job(unnamed(url)[0], None).company == company


def test_long_links_stay_distinct_and_short():
    labels = [source._job(unnamed(f"https://board.example/{'long-title-' * 9}{n}")[0], None).company
              for n in (1, 2)]
    # tailor names a folder after the first 60 characters of the company.
    assert labels[0][:60] != labels[1][:60] and max(map(len, labels)) <= 60


# --- half an answer -------------------------------------------------------


def test_a_model_failure_keeps_what_was_already_read(server, monkeypatch):
    """The page is paid for by then."""
    monkeypatch.setattr(source, "_chunks", lambda page: [page, "second", page])
    calls = []

    def extract(text):
        calls.append(text)
        if text == "second":
            raise SourceError("model is busy")
        return [{"title": "One", "company": "A", "url": f"/jobs/{11 + len(calls)}"}]

    errors = []
    jobs = source.fetch(block(server, "page"), extract, errors=errors)
    assert [job.url for job in jobs] == ["https://board.example/jobs/12"]
    assert len(calls) == 3
    assert len(errors) == 1 and "model is busy" in errors[0]


def test_a_model_that_keeps_failing_is_not_asked_for_every_piece(server, monkeypatch):
    monkeypatch.setattr(source, "_chunks", lambda page: ["x"] * 6)
    calls = []

    def extract(text):
        calls.append(text)
        raise SourceError("model is down")

    with pytest.raises(SourceError, match="model is down"):
        source.fetch(block(server, "page"), extract)
    assert len(calls) == 2


def test_one_bad_posting_does_not_fail_the_rest():
    postings = ingest.PagePostings.model_validate({"jobs": [
        {"title": "Good", "url": "/1", "company": None, "location": None,
         "description": None, "date": None},
        {"title": None, "url": None}, {"url": "/2"}, None, "text",
        {"title": "Number", "url": "/3", "company": 7, "location": ["Berlin"]},
    ]})
    found = [p.model_dump() for p in postings.jobs]
    assert [f["title"] for f in found if f["title"] and f["url"]] == ["Good", "Number"]
    assert source._job(found[0], BOARD).title == "Good"
    assert ingest.PagePostings.model_validate({"jobs": None}).jobs == []


# --- wrappers and related jobs --------------------------------------------

TWO = [{"title": "Backend", "url": "/1"}, {"title": "Frontend", "url": "/2", "company": "Sub"}]


def titles(value):
    return [(r["title"], r.get("company")) for r in source._records(value)]


def test_a_wrapper_is_not_the_job():
    wrapper = {"title": "Open positions", "company": "Acme", "url": "https://a.example"}
    expected = [("Backend", "Acme"), ("Frontend", "Sub")]
    assert titles({**wrapper, "jobs": TWO}) == expected
    assert titles({**wrapper, "description": "Join us", "data": {"items": TWO}}) == expected
    assert titles({"company": "Acme", "results": TWO}) == expected


@pytest.mark.parametrize("related", ["relatedJobs", "similar_jobs", "moreFromThisCompany"])
def test_related_jobs_do_not_replace_the_job(related):
    job = {"title": "Backend", "company": "Acme", "url": "/0"}
    others = [{"title": "Other", "company": "Beta", "url": "/9"}]
    assert titles({**job, related: others}) == [("Backend", "Acme")]


@pytest.mark.parametrize("evidence", [
    {"datePosted": "2026-12-01"}, {"jobId": 7}, {"employmentType": "FULL_TIME"},
    {"description": "You build", "location": "Berlin"},
])
def test_a_posting_with_a_plain_jobs_list_is_kept_beside_it(evidence):
    job = {"title": "Backend", "company": "Acme", "url": "/0", **evidence}
    others = [{"title": "Other", "company": "Beta", "url": "/9"}]
    assert titles({**job, "jobs": others}) == [("Backend", "Acme"), ("Other", "Beta")]


# --- redirected pages -----------------------------------------------------


def test_relative_links_use_the_final_address(server):
    """Apify reports where the page ended up in `fetch.loadedUrl`."""
    page = {"url": BOARD, "fetch": {"loadedUrl": "https://new.example/en/careers/"},
            "markdown": "[Dev](role/5)"}
    extract = reader("role/5")
    (job,) = source.fetch(canned(server, {"status": 200, "body": json.dumps(page)}), extract)
    assert job.url == "https://new.example/en/careers/role/5"


def test_records_use_their_own_final_address():
    records = [{"title": "T", "company": "C", "url": "x", "loadedUrl": f"https://{h}.example/a/"}
               for h in "pq"]
    jobs, _ = source._read([records], BOARD, None)
    assert [job.url for job in jobs] == ["https://p.example/a/x", "https://q.example/a/x"]


@pytest.mark.parametrize("final", ["", None, "javascript:x", 5, "/relative"])
def test_a_useless_final_address_is_ignored(final):
    assert source._base({"loadedUrl": final, "markdown": "x"}, BOARD) == BOARD


def test_test_connection_redacts_tool_name_and_required(monkeypatch):
    from types import SimpleNamespace

    secret_tool = SimpleNamespace(
        name=f"run_{TOKEN}",
        description=f"desc {TOKEN}",
        input_schema={"required": [f"param_{TOKEN}"]},
    )
    monkeypatch.setattr(source, "_call", lambda server, work, seconds: [secret_tool])
    result = source.test_connection({
        "provider": "custom", "url": "https://mcp.example/v1", "token": TOKEN,
    })
    assert TOKEN not in json.dumps(result)
    assert result["tools"][0]["name"] == "run_[redacted]"
    assert result["tools"][0]["required"] == ["param_[redacted]"]


@pytest.mark.parametrize("blank", ["", "   ", "\t\n", None])
def test_redact_does_not_corrupt_text_with_blank_or_whitespace_token(blank):
    assert source.redact({"url": "https://[bad", "token": blank}, "hello world") == "hello world"
    assert source._Server("", "https://mcp.example", blank or "").redact("a   b") == "a   b"


# --- Apify Actors: a run first, its rows afterwards ------------------------


def actor_row(number: int) -> dict:
    """A row with the field names agentx/all-jobs-scraper documents."""
    return {
        "platform": "Indeed", "platform_url": f"https://indeed.example/{number}",
        "official_url": f"https://acme.example/jobs/{number}", "title": f"Engineer {number}",
        "company_name": "Acme", "company_url": "https://indeed.example/cmp/acme",
        "location": {"raw": "Chemnitz, Sachsen", "country": "Germany"},
        "description": "Build things", "posted_date": "2026-12-01", "is_remote": False,
        "emails": None,
    }


@pytest.fixture
def actor(running):
    running.calls.clear()
    running.run_states, running.rows, running.page_max = ["RUNNING", "SUCCEEDED"], [], 1000
    yield running, {
        "provider": "custom", "url": running.url, "tool": "user--actor",
        "arguments": '{"keyword": "{target}"}', "targets": ["python"],
    }
    running.run_states, running.rows, running.page_max = [], [], 1000


def test_an_actor_run_is_waited_for_and_its_rows_are_read(actor):
    state, block = actor
    state.rows = [actor_row(n) for n in range(45)]
    jobs = source.fetch(block)
    assert len(jobs) == 45
    assert [c[0] for c in state.calls].count("actor") == 1  # started, and paid for, once
    first = jobs[0]
    assert (first.company, first.location) == ("Acme", "Chemnitz, Sachsen")
    assert first.url == "https://acme.example/jobs/0"
    assert first.posted_at.startswith("2026-12-01")


def test_every_row_paid_for_is_kept_and_every_target_is_run(actor):
    """A `max_jobs: 3` from an older config once kept 3 rows of a 30 row run,
    and never started the searches after it."""
    state, block = actor
    state.run_states = ["SUCCEEDED", "SUCCEEDED"]
    state.rows = [actor_row(n) for n in range(30)]
    jobs = source.fetch({**block, "targets": ["python", "ai"], "max_jobs": 3})
    assert len(jobs) == 30
    assert [c for c in state.calls if c[0] == "actor"] == [("actor", "python"), ("actor", "ai")]


def test_an_input_copied_from_the_apify_console_runs_as_it_is(actor):
    state, block = actor
    state.rows = [actor_row(1)]
    assert len(source.fetch({**block, "arguments": '{"keyword": "AI Engineer"}', "targets": []})) == 1
    assert ("actor", "AI Engineer") in state.calls


def test_a_server_that_never_stops_sending_rows_is_stopped(actor, monkeypatch):
    state, block = actor
    monkeypatch.setattr(source, "MAX_RUN_ROWS", 40)
    state.rows = [actor_row(n) for n in range(500)]
    assert len(source.fetch(block)) == 40


def test_a_page_of_rows_that_is_too_big_is_read_in_smaller_ones(actor):
    state, block = actor
    state.rows, state.page_max = [actor_row(n) for n in range(12)], 3
    assert len(source.fetch(block)) == 12


def test_a_failed_run_keeps_its_rows_or_says_it_failed(actor):
    state, block = actor
    state.run_states, state.rows = ["FAILED"], [actor_row(1)]
    assert len(source.fetch(block)) == 1
    state.run_states, state.rows = ["FAILED"], []
    with pytest.raises(SourceError, match="ended as FAILED"):
        source.fetch(block)


def test_an_empty_run_is_no_jobs_and_no_error(actor):
    _, block = actor
    errors: list[str] = []
    assert source.fetch(block, errors=errors) == [] and errors == []


def test_a_run_that_never_ends_is_stopped(actor, monkeypatch):
    state, block = actor
    monkeypatch.setattr(source, "RUN_TIMEOUT", 0)
    state.rows = [actor_row(1)]
    assert len(source.fetch(block)) == 1
    assert ("abort", "run1") in state.calls


def test_the_actor_named_in_the_address_is_not_taken_for_a_secret():
    block = {"provider": "apify", "token": TOKEN,
             "url": "https://mcp.apify.com/?tools=agentx/all-jobs-scraper"}
    text = source.redact(block, f"agentx/all-jobs-scraper {TOKEN}")
    assert "agentx/all-jobs-scraper" in text and TOKEN not in text
