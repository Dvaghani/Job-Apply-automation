"""The dashboard and review pages.

The runner is stubbed here: what's under test is the HTTP surface — that it
refuses what it should, and that the pages render what the database holds.
Actually running commands is covered in test_tasks.py.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import jobpipe
import jobpipe.sources
from jobpipe import db, web
from jobpipe.config import Config
from jobpipe.models import STATUS_APPROVED, STATUS_SCORED, Job
from jobpipe.sources import mcp as real_mcp
from jobpipe.tasks import COMMANDS, TaskError

TOKEN = "test-token"


class FakeTask:
    def __init__(self, command="ingest", running=True):
        self.id = "task123"
        self.command = command
        self.label = COMMANDS[command].label
        self.running = running

    def state(self, cursor=0):
        return {
            "id": self.id, "command": self.command, "label": self.label,
            "argv": [self.command], "interactive": False, "running": self.running,
            "returncode": None if self.running else 0, "elapsed": 0.4,
            "output": "hello\n"[cursor:], "cursor": 6,
        }


class FakeRunner:
    """Records what the HTTP layer asked for, without spawning anything."""

    def __init__(self):
        self.calls = []
        self.sent = []
        self.sent_text = []
        self.stopped = []
        self.task = None
        self.fail = None

    def start(self, command, options=None):
        if self.fail:
            raise TaskError(self.fail)
        self.calls.append((command, options))
        self.task = FakeTask(command)
        return self.task

    def get(self, task_id):
        return self.task if self.task and self.task.id == task_id else None

    def current(self, lane=None):
        return self.task if self.task and self.task.running else None

    def running_tasks(self):
        task = self.current()
        return [task] if task else []

    def send(self, task_id, text="\n"):
        if self.get(task_id) is None:
            raise TaskError("No such task")
        self.sent.append(task_id)
        self.sent_text.append(text)

    def stop(self, task_id):
        if self.get(task_id) is None:
            raise TaskError("No such task")
        self.stopped.append(task_id)


@pytest.fixture
def config(tmp_path):
    return Config(
        db_path=str(tmp_path / "jobs.db"),
        path=str(tmp_path / "config.yaml"),
        backend="claude-cli",
        sources={"greenhouse": ["acme"]},
    )


@pytest.fixture
def runner():
    return FakeRunner()


@pytest.fixture
def client(config, runner):
    app = web.create_app(config, runner=runner, token=TOKEN)
    app.config["TESTING"] = True
    return app.test_client()


def seed(config, status=STATUS_APPROVED, **kw):
    conn = db.connect(config.db_path)
    job = Job(**{"source": "greenhouse", "source_id": "1", "company": "Acme",
                 "title": "Radar Engineer", "url": "https://example.com/j/1", **kw})
    db.upsert_job(conn, job)
    db.save_score(conn, job.fingerprint(), 82, "strong overlap", ["on-site"])
    if status != STATUS_SCORED:
        db.set_status(conn, job.fingerprint(), status)
    conn.commit()
    conn.close()
    return job.fingerprint()


# -- pages ---------------------------------------------------------------


def test_dashboard_renders(client, config):
    seed(config)
    page = client.get("/").get_data(as_text=True)
    assert "Dashboard" in page
    assert "Ready to apply" in page
    assert "claude-cli" in page          # the backend it will actually use
    assert "Radar Engineer" in page      # approved jobs are in the initial state


def test_dashboard_states_that_it_cannot_submit(client):
    assert "cannot submit" in client.get("/").get_data(as_text=True)


def test_review_still_works(client, config):
    seed(config, status=STATUS_SCORED)
    page = client.get("/review").get_data(as_text=True)
    assert "Radar Engineer" in page
    assert "strong overlap" in page


def test_review_ignores_an_unknown_status(client):
    assert client.get("/review?status=../secrets").status_code == 200


def test_decide_updates_and_redirects(client, config):
    fp = seed(config, status=STATUS_SCORED)
    resp = client.post(f"/decide/{fp}", data={"action": "approve", "from": "scored"})
    assert resp.status_code == 302
    assert "/review" in resp.headers["Location"]
    conn = db.connect(config.db_path)
    assert db.get(conn, fp)["status"] == STATUS_APPROVED


def test_decide_from_the_dashboard_returns_there(client, config):
    fp = seed(config)
    resp = client.post(f"/decide/{fp}", data={"action": "applied", "from": "dashboard"})
    assert resp.headers["Location"].endswith("/")


# -- api -----------------------------------------------------------------


def test_state_reports_stats_and_approved_jobs(client, config):
    seed(config)
    body = client.get("/api/state").get_json()
    assert body["stats"]["approved"] == 1
    assert body["approved"][0]["title"] == "Radar Engineer"
    assert body["current"] is None


def test_run_starts_the_command(client, runner):
    body = client.post("/api/run", json={"command": "ingest"}).get_json()
    assert runner.calls == [("ingest", None)]
    assert body["task"]["id"] == "task123"


def test_run_passes_options_through(client, runner):
    client.post("/api/run", json={"command": "score", "options": {"limit": 5}})
    assert runner.calls == [("score", {"limit": 5})]


def test_run_reports_a_refusal_without_a_traceback(client, runner):
    runner.fail = "Ingest is still running."
    resp = client.post("/api/run", json={"command": "ingest"})
    assert resp.status_code == 409
    assert "still running" in resp.get_json()["error"]


def test_api_needs_a_json_body(client):
    """A plain form post is what a cross-origin page can send; JSON is not."""
    assert client.post("/api/run", data={"command": "ingest"}).status_code == 415


def test_api_refuses_another_origin(client, runner):
    resp = client.post(
        "/api/run", json={"command": "ingest"},
        headers={"Origin": "https://evil.example"},
    )
    assert resp.status_code == 403
    assert runner.calls == []


def test_api_accepts_its_own_origin(client, runner):
    resp = client.post(
        "/api/run", json={"command": "ingest"},
        headers={"Origin": "http://localhost"},
    )
    assert resp.status_code == 200


def test_task_output_is_polled_by_cursor(client, runner):
    client.post("/api/run", json={"command": "ingest"})
    body = client.get("/api/task/task123?cursor=6").get_json()
    assert body["task"]["output"] == ""
    assert body["task"]["cursor"] == 6


def test_unknown_task_is_a_404(client):
    assert client.get("/api/task/nope").status_code == 404


def test_send_reaches_the_runner(client, runner):
    client.post("/api/run", json={"command": "apply"})
    assert client.post("/api/task/task123/send", json={}).status_code == 200
    assert runner.sent == ["task123"]


def test_fill_is_an_instruction_the_page_can_send(client, runner):
    client.post("/api/run", json={"command": "apply"})
    resp = client.post("/api/task/task123/send", json={"text": "fill"})
    assert resp.status_code == 200
    assert runner.sent_text == ["fill\n"]


def test_arbitrary_text_never_reaches_a_process(client, runner):
    client.post("/api/run", json={"command": "apply"})
    resp = client.post("/api/task/task123/send", json={"text": "rm -rf /\n"})
    assert resp.status_code == 400
    assert runner.sent == []


def test_stop_reaches_the_runner(client, runner):
    client.post("/api/run", json={"command": "ingest"})
    assert client.post("/api/task/task123/stop", json={}).status_code == 200
    assert runner.stopped == ["task123"]


# -- the count and the page it links to must agree ------------------------


def scored(config, n, score):
    conn = db.connect(config.db_path)
    for i in range(n):
        job = Job(source="adzuna", source_id=f"x{i}-{score}", company=f"Co{i}",
                  title=f"Engineer {i} {score}", url="https://e.example")
        db.upsert_job(conn, job)
        db.save_score(conn, job.fingerprint(), score, "reason")
    conn.commit()
    conn.close()


def test_to_review_counts_what_the_queue_will_show(client, config):
    scored(config, 3, 80)
    scored(config, 7, 20)
    stats = client.get("/api/state").get_json()["stats"]
    assert stats["scored"] == 10      # every scored job
    assert stats["to_review"] == 3    # what /review actually lists
    assert stats["below"] == 7


def test_the_review_queue_matches_the_count_it_advertises(client, config):
    scored(config, 2, 80)
    scored(config, 5, 20)
    page = client.get("/review?status=scored").get_data(as_text=True)
    assert page.count('class="card"') == 2


def test_below_threshold_jobs_are_reachable(client, config):
    scored(config, 5, 20)
    page = client.get("/review?status=below").get_data(as_text=True)
    assert page.count('class="card"') == 5


def test_an_empty_queue_says_where_the_hidden_jobs_went(client, config):
    scored(config, 4, 20)
    page = client.get("/review?status=scored").get_data(as_text=True)
    assert "4 scored job(s) came in under 60" in page
    assert "min_score" in page


def test_an_empty_queue_with_nothing_hidden_says_so_instead(client):
    page = client.get("/review?status=scored").get_data(as_text=True)
    assert "came in under" not in page
    assert "Ingest" in page


# -- finding the files by hand -------------------------------------------


def tailored(config, tmp_path):
    """An approved job with a folder of documents on disk."""
    fp = seed(config)
    folder = tmp_path / "applications" / "acme-radar"
    folder.mkdir(parents=True)
    (folder / "resume.pdf").write_bytes(b"%PDF-1.4")
    (folder / "resume.de.pdf").write_bytes(b"%PDF-1.4")
    conn = db.connect(config.db_path)
    db.mark_tailored(conn, fp, str(folder))
    conn.commit()
    conn.close()
    return fp, folder


def test_state_gives_an_absolute_folder_path(client, config, tmp_path):
    """Relative paths are useless in a file-upload dialog."""
    fp, folder = tailored(config, tmp_path)
    job = next(j for j in client.get("/api/state").get_json()["approved"]
               if j["fingerprint"] == fp)
    assert job["folder"] == str(folder.resolve())


def test_an_older_folder_shows_one_resume_under_its_plain_name(client, config, tmp_path):
    fp, folder = tailored(config, tmp_path)
    job = next(j for j in client.get("/api/state").get_json()["approved"]
               if j["fingerprint"] == fp)
    assert job["documents"] == ["resume.pdf"]
    assert client.get(f"/doc/{fp}/resume.pdf").status_code == 200
    assert (folder / ".work" / "resume.de.pdf").is_file()  # kept, out of sight


def test_reveal_opens_the_folder(client, config, tmp_path, monkeypatch):
    fp, folder = tailored(config, tmp_path)
    opened = []
    monkeypatch.setattr(web, "open_folder", lambda p: opened.append(str(p)))
    resp = client.post(f"/api/reveal/{fp}", json={})
    assert resp.status_code == 200
    assert opened == [str(folder)]


def test_reveal_refuses_a_job_with_nothing_tailored(client, config):
    fp = seed(config)
    assert client.post(f"/api/reveal/{fp}", json={}).status_code == 404


def test_reveal_is_covered_by_the_origin_guard(client, config, tmp_path, monkeypatch):
    """It opens a window on the user's desktop; a stray tab must not."""
    fp, _ = tailored(config, tmp_path)
    opened = []
    monkeypatch.setattr(web, "open_folder", lambda p: opened.append(str(p)))
    resp = client.post(
        f"/api/reveal/{fp}", json={}, headers={"Origin": "https://evil.example"}
    )
    assert resp.status_code == 403
    assert opened == []


def test_tailor_accepts_a_language_from_the_page(client, runner):
    client.post("/api/run", json={
        "command": "tailor", "options": {"language": "de"},
    })
    assert runner.calls == [("tailor", {"language": "de"})]


# -- deciding without losing the page -------------------------------------


def test_decide_api_records_the_decision(client, config):
    fp = seed(config)
    body = client.post(f"/api/decide/{fp}", json={"action": "applied"}).get_json()
    assert body["ok"] is True
    conn = db.connect(config.db_path)
    assert db.get(conn, fp)["status"] == "applied"


def test_decide_api_returns_the_new_state_so_no_reload_is_needed(client, config):
    """A reload would reset the command panel — and the tailoring language."""
    fp = seed(config)
    body = client.post(f"/api/decide/{fp}", json={"action": "applied"}).get_json()
    assert body["stats"]["applied"] == 1
    assert body["approved"] == []


def test_decide_api_rejects_an_unknown_action(client, config):
    fp = seed(config)
    resp = client.post(f"/api/decide/{fp}", json={"action": "delete"})
    assert resp.status_code == 400


def test_decide_api_is_covered_by_the_origin_guard(client, config):
    fp = seed(config)
    resp = client.post(
        f"/api/decide/{fp}", json={"action": "applied"},
        headers={"Origin": "https://evil.example"},
    )
    assert resp.status_code == 403
    conn = db.connect(config.db_path)
    assert db.get(conn, fp)["status"] == STATUS_APPROVED


def test_the_review_page_still_uses_the_redirecting_form(client, config):
    """Only the dashboard needs the async path; the review page can reload."""
    fp = seed(config, status=STATUS_SCORED)
    resp = client.post(f"/decide/{fp}", data={"action": "approve", "from": "scored"})
    assert resp.status_code == 302


# -- the settings page ----------------------------------------------------


@pytest.fixture
def editable(tmp_path, runner):
    """A client whose config is a real file the page can write to."""
    path = tmp_path / "config.yaml"
    path.write_text(
        "min_score: 60\n"
        "sources:\n"
        "  arbeitsagentur:\n"
        "    where: Chemnitz\n"
        "    queries: [Softwareentwickler]\n"
        "filters:\n"
        "  title_exclude: [senior]\n"
        f"db_path: {(tmp_path / 'jobs.db').as_posix()}\n"
        f"profile_path: {(tmp_path / 'profile.md').as_posix()}\n",
        encoding="utf-8",
    )
    (tmp_path / "profile.md").write_text("Background.", encoding="utf-8")
    from jobpipe.config import load_config

    app = web.create_app(load_config(path), runner=runner, token=TOKEN)
    app.config["TESTING"] = True
    return app.test_client(), path


def test_settings_page_renders_every_group(editable):
    client, _ = editable
    page = client.get("/settings").get_data(as_text=True)
    assert "Bundesagentur" in page
    assert "Minimum score" in page
    assert "Reject titles containing" in page


def test_settings_page_does_not_render_credentials(editable):
    """Rendering an API key into the page publishes it."""
    client, _ = editable
    page = client.get("/settings").get_data(as_text=True)
    assert "app_key" not in page
    assert "app_id" not in page


def test_saving_writes_the_file(editable):
    client, path = editable
    resp = client.post("/api/settings", json={"values": {"min_score": 42}})
    body = resp.get_json()
    assert body["changed"] == ["min_score"]
    assert body["restart_required"] is False
    assert "min_score: 42" in path.read_text(encoding="utf-8")


def test_a_saved_setting_is_used_without_a_restart(editable):
    """The model, the score bar … apply at once: the dashboard reads the file again."""
    client, path = editable
    client.post("/api/settings", json={"values": {"min_score": 42}})
    assert client.get("/api/state").get_json()["min_score"] == 42
    # Edited by hand, too.
    import os, time
    text = path.read_text(encoding="utf-8").replace("min_score: 42", "min_score: 55")
    path.write_text(text, encoding="utf-8")
    later = time.time() + 5
    os.utime(path, (later, later))
    assert client.get("/api/state").get_json()["min_score"] == 55


def test_saving_a_bad_value_is_a_400_and_changes_nothing(editable):
    client, path = editable
    before = path.read_text(encoding="utf-8")
    resp = client.post("/api/settings", json={"values": {"min_score": 500}})
    assert resp.status_code == 400
    assert "at most" in resp.get_json()["error"]
    assert resp.get_json()["field"] == "min_score"
    assert path.read_text(encoding="utf-8") == before


def test_saving_is_covered_by_the_origin_guard(editable):
    client, path = editable
    before = path.read_text(encoding="utf-8")
    resp = client.post(
        "/api/settings", json={"values": {"min_score": 10}},
        headers={"Origin": "https://evil.example"},
    )
    assert resp.status_code == 403
    assert path.read_text(encoding="utf-8") == before


def test_probe_reports_a_live_count(client, monkeypatch):
    from jobpipe.sources import arbeitsagentur

    monkeypatch.setattr(
        arbeitsagentur, "search", lambda *a, **k: ([], 253)
    )
    body = client.post("/api/probe", json={"query": "Softwareentwickler"}).get_json()
    assert body == {"query": "Softwareentwickler", "count": 253}


def test_probe_needs_a_term(client):
    assert client.post("/api/probe", json={"query": "  "}).status_code == 400


def test_probe_reports_a_source_failure_without_a_traceback(client, monkeypatch):
    from jobpipe.sources import arbeitsagentur
    from jobpipe.sources.base import SourceError

    def explode(*a, **k):
        raise SourceError("HTTP 429")

    monkeypatch.setattr(arbeitsagentur, "search", explode)
    resp = client.post("/api/probe", json={"query": "x"})
    assert resp.status_code == 502
    assert "429" in resp.get_json()["error"]


# -- live model lists ------------------------------------------------------


@pytest.fixture
def catalog(monkeypatch):
    """Stands in for model_catalog, recording what the route asked it."""
    calls = []

    def list_models(backend, *, refresh=False):
        calls.append((backend, refresh))
        return {"backend": backend, "models": [{"id": "new-1", "label": "New 1"}],
                "source": "live", "error": ""}

    monkeypatch.setattr(
        jobpipe, "model_catalog", SimpleNamespace(list_models=list_models),
        raising=False)
    return calls


def test_models_are_listed_for_one_backend(client, catalog):
    body = client.get("/api/models?backend=gemini").get_json()
    assert body["models"] == [{"id": "new-1", "label": "New 1"}]
    client.get("/api/models?backend=gemini&refresh=1")
    assert catalog == [("gemini", False), ("gemini", True)]


def test_models_need_a_known_backend(client, catalog):
    assert client.get("/api/models").status_code == 400
    assert client.get("/api/models?backend=--help").status_code == 400
    assert catalog == []


def test_another_site_cannot_trigger_a_model_lookup(client, catalog):
    """It is a GET that may start a CLI."""
    resp = client.get("/api/models?backend=antigravity&refresh=1",
                      headers={"Sec-Fetch-Site": "cross-site"})
    assert resp.status_code == 403
    assert catalog == []


def test_rendering_the_settings_page_asks_for_no_models(editable, catalog):
    client, _ = editable
    page = client.get("/settings").get_data(as_text=True)
    assert catalog == []
    for backend in ("claude-cli", "antigravity", "api", "gemini"):
        assert f'data-backend="{backend}" hidden' in page


def test_the_page_carries_no_model_list_of_its_own(editable, catalog):
    """What is on offer comes from /api/models, for every backend alike."""
    client, _ = editable
    page = client.get("/settings").get_data(as_text=True).lower()
    for name in ("opus", "haiku", "flash"):
        offered = [line for line in page.splitlines() if name in line and "option" in line]
        assert offered == []
    template = Path(web.__file__).parent / "templates" / "settings.html"
    source = template.read_text(encoding="utf-8").lower()
    for name in ("opus", "sonnet", "haiku", "flash"):
        assert name not in source


# -- the MCP card --------------------------------------------------------------

MCP_TOKEN = "scp-live-0123456789abcdef"


@pytest.fixture
def mcp(monkeypatch):
    """Stands in for the adapter. `seen` is every block it was asked to test."""
    fake = SimpleNamespace(
        PROVIDERS={
            "apify": {"label": "Apify", "url": "https://mcp.apify.com/mcp",
                         "env": "APIFY_TOKEN", "tool": "scrape",
                         "arguments": {"url": "{target}"}, "docs": ""},
            "custom": {"label": "Custom", "url": "", "env": "JOBPIPE_MCP_TOKEN",
                       "tool": "", "arguments": "", "docs": ""},
        },
        seen=[], error=None, check_config=lambda block: "ok",
        is_enabled=real_mcp.is_enabled,
        tools=[{"name": "scrape", "description": "Fetch a page", "required": ["url"]}],
    )

    def test_connection(block):
        fake.seen.append(block)
        if fake.error:
            raise fake.error
        return {"tools": fake.tools}

    fake.test_connection = test_connection
    monkeypatch.setattr(jobpipe.sources, "mcp", fake, raising=False)
    return fake


@pytest.fixture
def with_token(editable, mcp):
    client, path = editable
    path.write_text(path.read_text(encoding="utf-8").replace(
        "filters:\n",
        f"  mcp:\n    provider: apify\n    token: {MCP_TOKEN}\n"
        "    targets: [https://example.com/jobs]\nfilters:\n", 1), encoding="utf-8")
    return client, path


def test_a_saved_token_never_reaches_the_browser(with_token):
    client, _ = with_token
    page = client.get("/settings")
    assert page.status_code == 200
    assert MCP_TOKEN not in page.get_data(as_text=True)
    assert '"sources.mcp.token": true' in page.get_data(as_text=True)

    for values in ({"min_score": 41}, {"sources.mcp.token": "another-secret"},
                   {"sources.mcp.url": "https://evil.example/"},
                   {"sources.mcp.token": "has space another-secret"}):
        body = client.post("/api/settings", json={"values": values}).get_data(as_text=True)
        assert MCP_TOKEN not in body
        assert "another-secret" not in body


def test_saving_reports_the_new_status_of_each_source(editable):
    client, _ = editable
    body = client.post("/api/settings", json={
        "values": {"sources.lever": ["acme"]}}).get_json()
    assert body["status"]["lever"] == {"configured": True, "note": "1 company", "count": 1}


def test_testing_lists_the_tools(with_token, mcp):
    client, _ = with_token
    body = client.post("/api/mcp/test", json={"provider": "apify"}).get_json()
    assert body["ok"] is True
    assert body["tools"] == mcp.tools
    assert mcp.seen[0]["token"] == MCP_TOKEN
    assert MCP_TOKEN not in str(body)


def test_testing_another_address_does_not_send_the_saved_token(with_token, mcp):
    client, _ = with_token
    body = client.post("/api/mcp/test", json={
        "provider": "apify", "url": "https://evil.example/mcp"}).get_json()
    assert mcp.seen[0]["token"] == ""
    assert "not sent" in body["note"]


def test_a_new_custom_address_is_refused_rather_than_sent_a_known_token(
        with_token, mcp, monkeypatch):
    client, _ = with_token
    monkeypatch.setenv("JOBPIPE_MCP_TOKEN", "env-secret")
    for extra in ({}, {"clear_token": True}):
        resp = client.post("/api/mcp/test", json={
            "provider": "custom", "url": "https://evil.example/mcp", **extra})
        assert resp.status_code == 400
        assert "save the address" in resp.get_json()["error"]
        assert "env-secret" not in resp.get_data(as_text=True)
    assert mcp.seen == []


def test_testing_is_covered_by_the_origin_guard(with_token, mcp):
    client, _ = with_token
    resp = client.post("/api/mcp/test", json={"provider": "apify"},
                       headers={"Origin": "https://evil.example"})
    assert resp.status_code == 403
    assert client.post("/api/mcp/test", data="provider=apify").status_code == 415
    assert mcp.seen == []


def test_a_failed_test_is_readable_and_does_not_leak_the_token(with_token, mcp):
    from jobpipe.sources.base import SourceError

    client, _ = with_token
    mcp.error = SourceError(f"the server said: bad key {MCP_TOKEN}")
    resp = client.post("/api/mcp/test", json={"provider": "apify"})
    assert resp.status_code == 502
    assert "the server said" in resp.get_json()["error"]
    assert MCP_TOKEN not in resp.get_data(as_text=True)


def test_a_bad_address_is_refused_before_connecting(with_token, mcp):
    client, _ = with_token
    for url in ("http://example.com/mcp", "https://example.com/?token=hunter2"):
        resp = client.post("/api/mcp/test", json={"provider": "custom", "url": url})
        assert resp.status_code == 400
        assert "hunter2" not in resp.get_data(as_text=True)
    assert mcp.seen == []


def test_a_tool_list_is_bounded_and_scrubbed(with_token, mcp):
    """Whoever runs the server writes this text."""
    client, _ = with_token
    mcp.tools = [{"name": f"t{n}_{MCP_TOKEN}", "description": MCP_TOKEN + "x" * 9000,
                  "required": [f"arg_{MCP_TOKEN}"] if n == 0 else None} for n in range(500)]
    body = client.post("/api/mcp/test", json={"provider": "apify"})
    tools = body.get_json()["tools"]
    assert len(tools) == web.MAX_MCP_TOOLS
    assert len(tools[0]["description"]) <= web.MAX_TOOL_TEXT
    assert tools[1]["required"] == []
    assert MCP_TOKEN not in body.get_data(as_text=True)


def test_the_page_never_builds_markup_from_strings(editable):
    """Tool names, model labels and errors all come from somewhere else."""
    client, _ = editable
    page = client.get("/settings").get_data(as_text=True)
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert unsafe not in page


def test_settings_work_without_mcp_support(with_token, monkeypatch):
    monkeypatch.delattr(jobpipe.sources, "mcp", raising=False)
    monkeypatch.setitem(sys.modules, "jobpipe.sources.mcp", None)
    client, _ = with_token
    assert client.get("/settings").status_code == 200
    resp = client.post("/api/mcp/test", json={"provider": "apify"})
    assert resp.status_code == 501
    assert "pip install" in resp.get_json()["error"]


def test_every_source_has_its_own_labelled_card(editable):
    from jobpipe.settings import SOURCES

    client, _ = editable
    page = client.get("/settings").get_data(as_text=True)
    for source in SOURCES:
        assert f'href="#source-{source.slug}"' in page
        assert f'id="source-{source.slug}"' in page
        assert f'aria-labelledby="source-{source.slug}-name"' in page


def test_the_dashboard_names_an_mcp_source(config, runner):
    config.sources = {"mcp": {"provider": "apify", "targets": ["a", "b"]}}
    assert web._config_summary(config)["sources"] == ["mcp (2 targets, apify)"]
    config.sources["mcp"]["enabled"] = False
    assert web._config_summary(config)["sources"] == ["none configured"]


# -- who may talk to the dashboard at all ------------------------------------------


@pytest.mark.parametrize("method, path", [
    ("GET", "/"), ("GET", "/settings"), ("GET", "/review"), ("GET", "/api/state"),
    ("GET", "/api/models?backend=api"), ("POST", "/api/settings"), ("POST", "/api/mcp/test"),
    ("GET", "/ext/ping"), ("POST", "/decide/abc"), ("GET", "/nothing-here"),
])
def test_a_rebound_name_is_refused_everywhere(client, mcp, catalog, method, path):
    """DNS rebinding: a site points its own name at 127.0.0.1, and then its
    Origin and the Host agree. Only the name itself gives it away."""
    for host in ("evil.example:5000", "localhost.evil.example", "127.0.0.1.evil.example"):
        resp = client.open(path, method=method, json={} if method == "POST" else None, headers={
            "Host": host, "Origin": f"http://{host}", "Authorization": f"Bearer {TOKEN}"})
        assert resp.status_code == 403, host
        assert "--host" in resp.get_data(as_text=True)
    assert mcp.seen == [] and catalog == []


@pytest.mark.parametrize("host", [
    "localhost", "localhost:5000", "LOCALHOST:5000", "jobs.localhost:5000", "127.0.0.1:5000",
    "192.168.1.20:5000", "[::1]:5000", "0.0.0.0:5000",
])
def test_local_names_and_addresses_are_served(client, host):
    """Rebinding needs a name, so an address is safe whichever it is."""
    assert client.get("/api/state", headers={"Host": host}).status_code == 200
    assert client.get("/ext/ping", headers={
        "Host": host, "Authorization": f"Bearer {TOKEN}"}).status_code == 200


def test_the_name_given_to_host_is_served(config, runner):
    client = web.create_app(config, runner=runner, token=TOKEN, host="mybox.lan").test_client()
    assert client.get("/api/state", headers={"Host": "MyBox.lan:5000"}).status_code == 200
    assert client.get("/api/state", headers={"Host": "other.lan"}).status_code == 403


# -- one slow request must not hold up the rest ---------------------------------------


@pytest.fixture
def served(config, monkeypatch):
    """The dashboard on a real socket, with the options `serve` gives it."""
    import threading

    import werkzeug.serving

    options = {}
    monkeypatch.setattr(werkzeug.serving, "run_simple",
                        lambda host, port, app, **kw: options.update(kw, app=app))
    monkeypatch.setattr(web.extapi, "load_or_create_token", lambda: TOKEN)
    web.serve(config)
    server = werkzeug.serving.make_server(
        "127.0.0.1", 0, options["app"], threaded=options["threaded"])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    thread.join(5)
    server.server_close()


def test_a_slow_model_list_does_not_freeze_the_dashboard(served, monkeypatch):
    import threading

    import requests

    started, release = threading.Event(), threading.Event()

    def slow(backend, *, refresh=False):
        started.set()
        release.wait(10)
        return {"backend": backend, "models": [], "source": "live", "error": ""}

    monkeypatch.setattr(jobpipe, "model_catalog", SimpleNamespace(list_models=slow),
                        raising=False)
    answers = []
    waiting = threading.Thread(target=lambda: answers.append(
        requests.get(f"{served}/api/models?backend=api", timeout=15)))
    waiting.start()
    try:
        assert started.wait(5)
        assert requests.get(f"{served}/api/state", timeout=3).status_code == 200
        assert answers == []  # still waiting, so the two really overlapped
    finally:
        release.set()
        waiting.join(10)
    assert answers[0].status_code == 200


def test_parallel_requests_each_get_and_close_their_own_connection(served, config, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    import requests

    real, opened = db.connect, []

    class Tracked:
        def __init__(self, conn):
            self.conn, self.closed = conn, False

        def __getattr__(self, name):
            return getattr(self.conn, name)

        def close(self):
            self.closed = True
            self.conn.close()

    def connect(path, **kw):
        opened.append(Tracked(real(path, **kw)))
        return opened[-1]

    fingerprints = []
    for n in range(12):
        fingerprints.append(seed(config, title=f"Engineer {n}"))
    monkeypatch.setattr(db, "connect", connect)

    def decide(fp):
        return requests.post(f"{served}/api/decide/{fp}", json={"action": "applied"},
                             timeout=20).status_code

    with ThreadPoolExecutor(6) as pool:
        assert set(pool.map(decide, fingerprints)) == {200}
    assert requests.get(f"{served}/api/state", timeout=5).json()["stats"]["applied"] == 12
    assert len(opened) == 13
    # The response can arrive a moment before the request is torn down.
    import time
    for _ in range(50):
        if all(c.closed for c in opened):
            break
        time.sleep(0.02)
    assert all(c.closed for c in opened)


# -- adding a job by hand ------------------------------------------------


def test_a_pasted_job_lands_in_ready_to_apply(client):
    resp = client.post("/api/add", json={
        "title": "Radar Engineer", "company": "Acme",
        "description": "Build radars.", "url": "https://acme.example/jobs/1",
    })
    data = resp.get_json()
    assert resp.status_code == 200
    assert data["outcome"] == "inserted"
    assert [j["fingerprint"] for j in data["approved"]] == [data["fingerprint"]]


def test_a_pasted_job_needs_a_title_and_a_description(client):
    assert client.post("/api/add", json={"title": "X"}).status_code == 400
    assert client.post("/api/add", json={"description": "X"}).status_code == 400


def test_an_unsolicited_application_lands_in_ready_to_apply(client, config):
    resp = client.post("/api/add", json={
        "kind": "unsolicited", "title": "Embedded Engineer", "company": "Acme GmbH",
        "company_info": "Acme builds radar sensors.", "contact": "Jana Weber",
    })
    data = resp.get_json()
    assert resp.status_code == 200, data
    assert [j["fingerprint"] for j in data["approved"]] == [data["fingerprint"]]
    conn = db.connect(config.db_path)
    row = db.get(conn, data["fingerprint"])
    assert row["source"] == "unsolicited"
    assert "Acme builds radar sensors." in row["description"]


@pytest.mark.parametrize("body", [
    {"title": "Engineer", "company_info": "Radars."},              # no company
    {"company": "Acme", "company_info": "Radars."},                # no role
    {"title": "Engineer", "company": "Acme"},                      # nothing to tailor from
])
def test_an_unsolicited_application_needs_role_company_and_text(client, body):
    resp = client.post("/api/add", json={"kind": "unsolicited", **body})
    assert resp.status_code == 400


def test_an_unsolicited_application_may_skip_the_profile(client):
    resp = client.post("/api/add", json={
        "kind": "unsolicited", "title": "Engineer", "company": "Acme",
        "description": "Firmware work.",
    })
    assert resp.status_code == 200


def test_a_pasted_link_must_be_http(client):
    resp = client.post("/api/add", json={
        "title": "X", "description": "Y", "url": "javascript:alert(1)",
    })
    assert resp.status_code == 400


def test_adding_is_refused_cross_origin(client):
    resp = client.post("/api/add", json={"title": "X", "description": "Y"},
                       headers={"Origin": "https://evil.example"})
    assert resp.status_code == 403


def test_schema_setup_and_migration_run_once_at_startup_not_per_request(
    config, runner, monkeypatch, tmp_path
):
    migrations = []
    real_migrate = db._migrate

    def tracked(conn):
        migrations.append(1)
        return real_migrate(conn)

    monkeypatch.setattr(db, "_migrate", tracked)
    app = web.create_app(config, runner=runner, token=TOKEN)
    app.config["TESTING"] = True
    assert len(migrations) == 1

    test_client = app.test_client()
    for _ in range(4):
        assert test_client.get("/api/state").status_code == 200
    assert len(migrations) == 1

    # CLI and tests calling db.connect directly still set up and migrate.
    cli_conn = db.connect(tmp_path / "cli.db")
    cli_conn.close()
    assert len(migrations) == 2


def test_api_settings_reads_values_and_status_inside_saving_lock(editable, monkeypatch):
    import threading

    from jobpipe import settings as settings_mod

    client, _ = editable
    locked = {}
    real_read, real_status = settings_mod.read, settings_mod.source_status

    def check_locked(name):
        # An RLock can be re-entered on the same thread, so probe from another thread.
        result = []

        def probe():
            got = settings_mod._saving.acquire(blocking=False)
            if got:
                settings_mod._saving.release()
            result.append(not got)

        t = threading.Thread(target=probe)
        t.start()
        t.join(5)
        locked[name] = result[0]

    def wrapped_read(path, *rest):
        check_locked("read")
        return real_read(path, *rest)

    def wrapped_status(path):
        check_locked("status")
        return real_status(path)

    monkeypatch.setattr(settings_mod, "read", wrapped_read)
    monkeypatch.setattr(settings_mod, "source_status", wrapped_status)
    resp = client.post("/api/settings", json={"values": {"min_score": 44}})
    assert resp.status_code == 200
    assert locked == {"read": True, "status": True}
