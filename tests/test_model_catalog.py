"""Live model lists, and what "auto" picks from them. No network."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from jobpipe import doctor, model_catalog, onboarding
from jobpipe.config import DEFAULT_CONFIG_TEXT, Config, load_config
from jobpipe.llm import LLMError
from jobpipe.model_catalog import AUTO, list_models, resolve


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    model_catalog._clear_cache()
    # No test may start the real CLIs.
    (tmp_path / "bin").mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    for name in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    yield
    model_catalog._clear_cache()


def ids(result):
    return [m["id"] for m in result["models"]]


# --- Antigravity ----------------------------------------------------------

# What `agy models` really prints: the list on stdout, a spinner on stderr.
AGY_OUT = (
    "gemini-4-neon-high\tGemini 4 Neon (High)\n"
    "gemini-pro-orchestrator\tOrchestrator (Carbon)\n"
    "claude-opus-5-5-low\tClaude Opus 5.5 (Low)\n"
)
AGY_SPIN = "\r⠋ Fetching available models...\r⠙ Fetching available models...\r\x1b[K"


@pytest.fixture
def agy(monkeypatch):
    state = SimpleNamespace(calls=0, stdout=AGY_OUT, stderr=AGY_SPIN, code=0, raises=None)

    def run(cmd, **kwargs):
        assert cmd == ["agy", "models"] and kwargs["timeout"]
        state.calls += 1
        if state.raises:
            raise state.raises
        return subprocess.CompletedProcess(cmd, state.code, state.stdout, state.stderr)

    monkeypatch.setattr(model_catalog.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(model_catalog.subprocess, "run", run)
    return state


def test_agy_list_is_parsed(agy):
    assert list_models("antigravity") == {
        "backend": "antigravity",
        "models": [
            {"id": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"},
            {"id": "gemini-pro-orchestrator", "label": "Orchestrator (Carbon)"},
            {"id": "claude-opus-5-5-low", "label": "Claude Opus 5.5 (Low)"},
        ],
        "source": "live",
        "error": "",
    }


def test_agy_noise_on_stdout_is_not_a_model(agy):
    agy.stdout = "Fetching available models...\n\nwarning: a\tb\n" + AGY_OUT
    assert len(list_models("agy")["models"]) == 3


def test_agy_failure_is_reported_without_the_spinner(agy):
    agy.code, agy.stdout = 1, ""
    agy.stderr = AGY_SPIN + "authentication required\n"
    got = list_models("antigravity")
    assert got["source"] == "unavailable" and got["models"] == []
    assert "authentication required" in got["error"]
    assert "Fetching" not in got["error"]


@pytest.mark.parametrize("exc", [
    subprocess.TimeoutExpired("agy", 1), OSError("nope"), ValueError("surprise"),
])
def test_agy_exceptions_never_escape(agy, exc):
    agy.raises = exc
    got = list_models("antigravity")
    assert got["source"] == "unavailable" and got["error"]


def test_agy_missing_or_silent_is_unavailable(agy, monkeypatch):
    agy.stdout = ""
    assert "empty" in list_models("antigravity")["error"]
    monkeypatch.setattr(model_catalog.shutil, "which", lambda name: None)
    assert "not on PATH" in list_models("antigravity", refresh=True)["error"]


# --- cache ----------------------------------------------------------------

def test_second_call_is_cached_until_refresh_or_expiry(agy, monkeypatch):
    list_models("antigravity")
    assert list_models("antigravity")["source"] == "cache"
    assert agy.calls == 1
    assert list_models("antigravity", refresh=True)["source"] == "live"
    assert agy.calls == 2
    monkeypatch.setattr(model_catalog, "CACHE_SECONDS", 0)
    assert list_models("antigravity")["source"] == "live"


def test_a_failure_keeps_the_earlier_list(agy):
    list_models("antigravity")
    agy.raises = OSError("gone")
    got = list_models("antigravity", refresh=True)
    assert len(got["models"]) == 3
    assert got["source"] == "cache" and "gone" in got["error"]


@pytest.fixture
def clock(monkeypatch):
    """A clock for the catalog that only moves when told to."""
    now = SimpleNamespace(value=1000.0)
    monkeypatch.setattr(model_catalog, "time", SimpleNamespace(monotonic=lambda: now.value))
    return now


@pytest.mark.parametrize("had_a_list", [False, True])
def test_a_failure_is_not_retried_at_once(agy, clock, had_a_list):
    if had_a_list:
        list_models("antigravity")
    clock.value += model_catalog.CACHE_SECONDS + 1
    agy.raises, agy.calls = OSError("gone"), 0
    for _ in range(3):
        got = list_models("antigravity")
        assert got["source"] == ("cache" if had_a_list else "unavailable")
        assert bool(got["models"]) is had_a_list and "gone" in got["error"]
    assert agy.calls == 1

    list_models("antigravity", refresh=True)
    assert agy.calls == 2                # asked to, so it tries
    clock.value += model_catalog.COOLDOWN_SECONDS + 1
    agy.raises = None
    assert list_models("antigravity")["source"] == "live"


def test_a_refresh_that_works_ends_the_cooldown(agy, clock):
    agy.raises = OSError("gone")
    list_models("antigravity")
    agy.raises = None
    assert list_models("antigravity", refresh=True)["source"] == "live"
    got = list_models("antigravity")
    assert got["source"] == "cache" and got["error"] == ""


def test_a_missing_key_is_noticed_as_soon_as_it_is_set(gemini, monkeypatch):
    gemini.pages = [google("gemini-3-flash")]
    monkeypatch.delenv("GEMINI_API_KEY")
    assert list_models("gemini")["source"] == "unavailable"
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    assert list_models("gemini")["source"] == "live"


def test_editing_a_result_does_not_edit_the_cache(agy):
    got = list_models("antigravity")
    got["models"][0]["id"] = "changed"
    got["models"].clear()
    assert ids(list_models("antigravity"))[0] == "gemini-4-neon-high"


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("refresh", [False, True])
def test_threads_share_one_fetch(agy, monkeypatch, fails, refresh):
    real, arrived = model_catalog.subprocess.run, threading.Barrier(8)

    def slow(cmd, **kwargs):
        time.sleep(0.3)
        if fails:
            agy.calls += 1
            raise OSError("down")
        return real(cmd, **kwargs)

    monkeypatch.setattr(model_catalog.subprocess, "run", slow)
    results = []

    def ask():
        arrived.wait()
        results.append(list_models("antigravity", refresh=refresh))

    threads = [threading.Thread(target=ask) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert agy.calls == 1
    assert len(results) == 8
    assert all(bool(r["error"]) is fails and bool(r["models"]) is not fails for r in results)


# --- Anthropic API --------------------------------------------------------

def claude(model_id, day=1, line="opus", lifecycle="active", name=None):
    return SimpleNamespace(
        id=model_id, display_name=name or model_id, line=line, lifecycle=lifecycle,
        created_at=datetime(2026, 1, day, tzinfo=timezone.utc),
    )


@pytest.fixture
def anthropic_api(monkeypatch):
    import anthropic

    state = SimpleNamespace(records=[], raises=None, calls=0)

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["timeout"]
            self.models = self

        def list(self, **kwargs):
            state.calls += 1
            if state.raises:
                raise state.raises
            return SimpleNamespace(
                iter_pages=lambda: iter([SimpleNamespace(data=state.records)])
            )

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-sekret")
    monkeypatch.setattr(anthropic, "Anthropic", Client)
    return state


def test_api_list_and_newest_opus(anthropic_api):
    anthropic_api.records = [
        claude("claude-sonnet-9", 9, "sonnet", name="Claude Sonnet 9"),
        claude("claude-opus-8", 3), claude("claude-opus-7", 2),
        claude("claude-opus-old", 1, lifecycle="deprecated", name="Old"),
        claude("claude-opus-gone", 1, lifecycle="retired"),
    ]
    got = list_models("api")
    assert got["source"] == "live"
    assert got["models"][0] == {"id": "claude-sonnet-9", "label": "Claude Sonnet 9"}
    assert got["models"][-1]["label"] == "Old (deprecated)"
    assert "claude-opus-gone" not in ids(got)
    assert resolve("api", AUTO) == "claude-opus-8"


def test_api_auto_skips_a_deprecated_opus(anthropic_api):
    anthropic_api.records = [
        claude("claude-opus-8", 3, lifecycle="deprecated"), claude("claude-opus-7", 2),
    ]
    assert resolve("api", "auto") == "claude-opus-7"


def test_api_ties_break_by_version_whatever_the_order(anthropic_api):
    records = [claude("claude-opus-9"), claude("claude-opus-10"),
               claude("claude-opus-9-20260101")]
    for ordering in (records, records[::-1]):
        model_catalog._clear_cache()
        anthropic_api.records = ordering
        assert resolve("api", "auto") == "claude-opus-10"


def test_api_without_line_falls_back_to_the_id(anthropic_api):
    anthropic_api.records = [
        SimpleNamespace(id="claude-opus-7", created_at="2026-01-02T00:00:00Z"),
        SimpleNamespace(id="claude-haiku-9", created_at="2026-01-09T00:00:00Z"),
    ]
    assert resolve("api", "auto") == "claude-opus-7"


def test_api_follows_every_page_through_the_real_sdk(monkeypatch):
    """The real client and page objects, over a fake transport."""
    import anthropic

    httpx = pytest.importorskip("httpx2")

    def record(model_id, day):
        return {
            "type": "model", "id": model_id, "display_name": model_id, "line": "opus",
            "lifecycle": "active", "created_at": f"2026-01-0{day}T00:00:00Z",
        }

    def handler(request):
        second = request.url.params.get("after_id") == "claude-opus-7"
        page = [record("claude-opus-8", 2)] if second else [record("claude-opus-7", 1)]
        return httpx.Response(200, json={
            "data": page, "has_more": not second,
            "first_id": page[0]["id"], "last_id": page[0]["id"],
        })

    real = anthropic.Anthropic
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: real(
        http_client=httpx.Client(transport=httpx.MockTransport(handler)), **kw))
    assert ids(list_models("api")) == ["claude-opus-7", "claude-opus-8"]
    assert resolve("api", "auto") == "claude-opus-8"


def test_api_list_that_never_ends_is_cut_off(anthropic_api, monkeypatch):
    import anthropic

    fetched = []

    def endless():
        while True:
            fetched.append(1)
            assert len(fetched) <= model_catalog.MAX_PAGES
            yield SimpleNamespace(data=[claude(f"claude-opus-{len(fetched)}")])

    class Client:
        def __init__(self, **kwargs):
            self.models = SimpleNamespace(
                list=lambda **kw: SimpleNamespace(iter_pages=endless))

    monkeypatch.setattr(anthropic, "Anthropic", Client)
    assert len(list_models("api")["models"]) == model_catalog.MAX_PAGES


def test_api_without_a_key_says_so(monkeypatch):
    got = list_models("api")
    assert got["source"] == "unavailable" and "ANTHROPIC_API_KEY" in got["error"]
    with pytest.raises(LLMError, match="(?s)ANTHROPIC_API_KEY.*pick a model explicitly"):
        resolve("api", "auto")


def test_api_errors_never_quote_the_key(anthropic_api):
    anthropic_api.raises = RuntimeError("bad header sk-sekret")
    got = list_models("api")
    assert got["source"] == "unavailable" and "sekret" not in got["error"]


# --- Gemini ---------------------------------------------------------------

@pytest.fixture
def gemini(monkeypatch):
    import requests

    state = SimpleNamespace(pages=[], calls=[], status=200, body=None, raises=None)

    def get(url, params=None, headers=None, timeout=None, allow_redirects=True):
        state.calls.append((url, dict(params), headers))
        assert timeout and allow_redirects is False
        if state.raises:
            raise state.raises
        index = int(params.get("pageToken") or 0)
        body = state.body or {"models": state.pages[index]}
        if index + 1 < len(state.pages):
            body["nextPageToken"] = str(index + 1)
        return SimpleNamespace(status_code=state.status, json=lambda: body, text=str(body))

    monkeypatch.setenv("GEMINI_API_KEY", "sekret")
    monkeypatch.setattr(requests, "get", get)
    return state


def google(*names, methods=("generateContent",)):
    return [{"name": f"models/{n}", "displayName": n.title(),
             "supportedGenerationMethods": list(methods)} for n in names]


def test_gemini_reads_all_pages_and_filters(gemini):
    gemini.pages = [
        google("gemini-3-flash") + google("gemini-embedding-2", methods=["embedContent"]),
        google("gemini-3.1-pro-preview"),
    ]
    got = list_models("gemini")
    assert got["models"] == [
        {"id": "gemini-3-flash", "label": "Gemini-3-Flash"},
        {"id": "gemini-3.1-pro-preview", "label": "Gemini-3.1-Pro-Preview"},
    ]
    assert len(gemini.calls) == 2
    for url, params, headers in gemini.calls:
        assert "sekret" not in url and "sekret" not in str(params)
        assert headers == {"x-goog-api-key": "sekret"}


def test_gemini_auto_takes_only_the_stable_flash_text_model(gemini):
    gemini.pages = [google(
        "gemini-3.8-flash", "gemini-3.10-flash", "gemini-3.9-flash", "gemini-flash-latest",
        "gemini-9-flash-lite", "gemini-9-flash-image", "gemini-9-flash-lite-image",
        "gemini-9-flash-tts", "gemini-9-flash-preview", "gemini-9-flash-preview-09-2030",
        "gemini-9-flash-live", "gemini-9-flash-live-preview", "gemini-9-flash-exp",
        "gemini-9-flash-native-audio", "gemini-9-flash-8b", "gemini-omni-9-flash",
        "gemini-9-pro", "gemini-9-neon",
    )]
    assert resolve("gemini", "auto") == "gemini-3.10-flash"


@pytest.mark.parametrize("names, expected", [
    (["gemini-3-flash-002", "gemini-3-flash", "gemini-3-flash-001"], "gemini-3-flash"),
    (["gemini-3-flash-001", "gemini-3-flash-010", "gemini-3-flash-002"], "gemini-3-flash-010"),
    (["gemini-4-flash", "gemini-3.9-flash"], "gemini-4-flash"),
    (["gemini-3.0-flash", "gemini-3-flash"], "gemini-3-flash"),
])
def test_gemini_auto_is_numeric_and_order_free(names, expected):
    for ordering in (names, names[::-1]):
        assert model_catalog._newest_flash(ordering) == expected


def test_gemini_auto_without_a_candidate_raises(gemini):
    gemini.pages = [google("gemini-4-neon")]
    with pytest.raises(LLMError, match="No suitable model.*explicitly"):
        resolve("gemini", "auto")


def test_gemini_errors_never_quote_the_key(gemini):
    import requests

    gemini.status, gemini.body = 400, {"error": {"message": "API key sekret not valid"}}
    got = list_models("gemini")
    assert "not valid" in got["error"] and "sekret" not in got["error"]

    gemini.raises = requests.exceptions.InvalidHeader("bad value 'sekret'")
    got = list_models("gemini", refresh=True)
    assert "InvalidHeader" in got["error"] and "sekret" not in got["error"]


def test_gemini_entries_without_a_name_are_skipped(gemini):
    nameless = [{"name": n, "displayName": "Ghost",
                 "supportedGenerationMethods": ["generateContent"]}
                for n in (None, "", "models/", "models/ ")]
    missing = [{"supportedGenerationMethods": ["generateContent"]}]
    gemini.pages = [nameless + missing + google("gemini-3-flash")]
    assert ids(list_models("gemini")) == ["gemini-3-flash"]


def test_gemini_lists_media_models_it_cannot_rule_out(gemini):
    names = ["gemini-3-flash", "gemini-3-flash-image", "gemini-3-flash-tts"]
    gemini.pages = [google(*names)]
    assert ids(list_models("gemini")) == names


def test_a_blank_key_does_not_hide_a_good_one(gemini, monkeypatch):
    from jobpipe.llm import GeminiApiBackend

    gemini.pages = [google("gemini-3-flash")]
    monkeypatch.setenv("GEMINI_API_KEY", " ")
    monkeypatch.setenv("GOOGLE_API_KEY", " good\n")
    assert list_models("gemini")["source"] == "live"
    assert gemini.calls[0][2] == {"x-goog-api-key": "good"}
    assert GeminiApiBackend("m").api_key == "good"


def test_a_blank_key_is_no_key(monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.setenv(name, " ")
    for backend in ("api", "gemini"):
        assert "is not set" in list_models(backend)["error"]
        assert doctor.check_backend(Config(backend=backend))[0][0] == doctor.FAIL
    assert not any(b["available"] for b in onboarding.detect_backends(Config()))


def test_gemini_rubbish_is_an_error_not_a_crash(gemini):
    gemini.body = ["not", "a", "mapping"]
    assert "unexpected shape" in list_models("gemini")["error"]


# --- Claude CLI -----------------------------------------------------------

CLAUDE_MODELS = [
    {"value": "default", "resolvedModel": "claude-opus-8", "displayName": "Default"},
    {"value": "opus", "resolvedModel": "claude-opus-8", "displayName": "Opus 8"},
    {"value": "sonnet[1m]", "resolvedModel": "claude-sonnet-8", "displayName": "Sonnet"},
    {"value": "claude-opus-7", "resolvedModel": "claude-opus-7", "displayName": "Opus 7"},
    {"value": "claude-opus-6"},
]

# Stands in for the CLI: records how it was started, waits for the request,
# then runs the test's own lines. `reply` answers the way the real one does,
# account details included.
FAKE_CLAUDE = """
import json, os, sys, time, subprocess
log = {log!r}
with open(log, "a") as f:
    f.write(json.dumps({{"pid": os.getpid(), "cwd": os.getcwd(),
                        "files": os.listdir("."), "argv": sys.argv[1:]}}) + chr(10))
def say(value):
    print(value if isinstance(value, str) else json.dumps(value), flush=True)
def reply(models, request_id=None, subtype="success"):
    say({{"type": "control_response", "response": {{
        "subtype": subtype, "request_id": request_id or request["request_id"],
        "error": "someone@private.example",
        "response": {{"models": models, "pid": 4242,
                     "account": {{"email": "someone@private.example"}}}}}}}})
request = json.loads(sys.stdin.readline())
assert request["request"] == {{"subtype": "initialize"}}
MODELS = {models!r}
{body}
"""


@pytest.fixture
def claude_cli(monkeypatch, tmp_path):
    if os.name == "nt":
        pytest.skip("the fake CLI is a shell script")
    log = tmp_path / "starts.jsonl"

    def install(body):
        script = tmp_path / "fake_claude.py"
        script.write_text(
            FAKE_CLAUDE.format(log=str(log), models=CLAUDE_MODELS, body=body),
            encoding="utf-8",
        )
        binary = tmp_path / "bin" / "claude"
        binary.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n'
        )
        binary.chmod(0o755)

    def starts():
        return [json.loads(line) for line in log.read_text().splitlines()]

    return SimpleNamespace(install=install, starts=starts)


def assert_reaped(pid):
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_claude_cli_lists_its_models(claude_cli):
    claude_cli.install("reply(MODELS); sys.stdin.read()")
    assert list_models("claude-code") == {
        "backend": "claude-cli",
        "models": [
            {"id": "opus", "label": "Opus 8 (opus, always the newest)"},
            {"id": "sonnet[1m]",
             "label": "claude-sonnet-8 (sonnet[1m], always the newest)"},
            {"id": "claude-opus-7", "label": "Opus 7 (claude-opus-7)"},
            {"id": "claude-opus-6", "label": "claude-opus-6"},
        ],
        "source": "live",
        "error": "",
    }
    assert list_models("claude-cli")["source"] == "cache"
    (start,) = claude_cli.starts()
    assert_reaped(start["pid"])
    assert start["files"] == [] and start["cwd"] != os.getcwd()
    assert not os.path.exists(start["cwd"])
    assert start["argv"][-2:] == ["--setting-sources", ""]


def test_claude_cli_noise_before_the_answer_is_skipped(claude_cli):
    claude_cli.install(
        'say("Update available!"); say("{broken"); say("[1, 2]"); say("null")\n'
        'say({"type": "system", "subtype": "init"})\n'
        'say({"type": "control_response", "response": "odd"})\n'
        'reply([{"value": "wrong"}], request_id="someone-else")\n'
        "reply(MODELS)"
    )
    assert ids(list_models("claude-cli"))[0] == "opus"


def test_claude_cli_without_an_answer_times_out_and_is_reaped(claude_cli, monkeypatch):
    """Even when a process it started still holds the pipe open."""
    monkeypatch.setattr(model_catalog, "CLAUDE_TIMEOUT", 1)
    claude_cli.install(
        'subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])\n'
        "time.sleep(60)"
    )
    began = time.monotonic()
    got = list_models("claude-cli")
    assert time.monotonic() - began < 10
    assert got["source"] == "aliases" and "within 1s" in got["error"]
    assert ids(got) == ["opus", "sonnet", "haiku"]
    assert_reaped(claude_cli.starts()[0]["pid"])


def test_claude_cli_that_lingers_after_answering_is_killed(claude_cli, monkeypatch):
    monkeypatch.setattr(model_catalog, "CLAUDE_EXIT_GRACE", 0.2)
    claude_cli.install("reply(MODELS); time.sleep(60)")
    assert list_models("claude-cli")["source"] == "live"
    assert_reaped(claude_cli.starts()[0]["pid"])


@pytest.mark.parametrize("body", [
    "sys.exit(1)",
    'reply("not a list")',
    "reply([])",
    'reply([None, 5, {}, {"value": 3}, {"value": "--flag"}, {"value": "a b"}])',
    'reply(MODELS, subtype="error")',
    'say({"type": "control_response", "response": {"subtype": "success", '
    '"request_id": request["request_id"], "response": ["someone@private.example"]}})',
])
def test_claude_cli_odd_answers_fall_back_to_the_aliases(claude_cli, caplog, body):
    claude_cli.install(body)
    got = list_models("claude-cli")
    assert ids(got) == ["opus", "sonnet", "haiku"]
    assert got["source"] == "aliases" and "claude CLI" in got["error"]
    assert "private" not in str(got) + caplog.text
    assert_reaped(claude_cli.starts()[0]["pid"])


def test_claude_cli_account_details_go_nowhere(claude_cli, caplog):
    caplog.set_level("DEBUG")
    claude_cli.install("reply(MODELS)")
    got = list_models("claude-cli")
    kept = str(got) + caplog.text + repr(model_catalog._slots["claude-cli"])
    assert "private" not in kept and "4242" not in kept


def test_claude_cli_failure_keeps_the_earlier_list(claude_cli):
    claude_cli.install("reply(MODELS)")
    before = ids(list_models("claude-cli"))
    claude_cli.install("sys.exit(3)")
    got = list_models("claude-cli", refresh=True)
    assert ids(got) == before
    assert got["source"] == "cache" and "exited 3" in got["error"]


def test_missing_claude_cli_offers_the_aliases():
    got = list_models("claude-cli")
    assert ids(got) == ["opus", "sonnet", "haiku"]
    assert got["source"] == "aliases" and "not on PATH" in got["error"]


def test_api_ids_join_only_when_the_claude_cli_fails(claude_cli, anthropic_api):
    anthropic_api.records = [claude("claude-opus-5-api")]
    claude_cli.install("reply(MODELS)")
    assert "claude-opus-5-api" not in ids(list_models("claude-cli"))
    assert anthropic_api.calls == 0

    model_catalog._clear_cache()
    claude_cli.install("sys.exit(1)")
    got = list_models("claude-cli")
    assert ids(got) == ["opus", "sonnet", "haiku", "claude-opus-5-api"]
    assert got["source"] == "aliases" and got["error"]


# --- resolve --------------------------------------------------------------

def test_explicit_ids_pass_through_without_a_lookup(monkeypatch):
    monkeypatch.setattr(model_catalog, "_load", lambda *a: pytest.fail("looked up"))
    for backend in ("api", "gemini", "antigravity", "claude-cli"):
        assert resolve(backend, "some-old-model-1") == "some-old-model-1"


def test_explicit_ids_lose_surrounding_whitespace():
    assert resolve("claude-cli", " opus\n") == "opus"


def test_auto_on_a_cli_needs_no_list(monkeypatch):
    monkeypatch.setattr(model_catalog, "_load", lambda *a: pytest.fail("looked up"))
    for backend in ("claude-cli", "cli", "antigravity", "agy"):
        for model in (AUTO, "Auto", "", None):
            assert resolve(backend, model) == ""


def test_auto_survives_on_the_earlier_list(gemini):
    gemini.pages = [google("gemini-3-flash")]
    list_models("gemini")
    gemini.status = 500
    list_models("gemini", refresh=True)
    assert resolve("gemini", "auto") == "gemini-3-flash"


def test_unknown_backend():
    assert list_models("gpt")["source"] == "unavailable"
    with pytest.raises(LLMError, match="unknown backend"):
        resolve("gpt", "auto")


# --- defaults -------------------------------------------------------------

def test_absent_keys_default_to_auto(tmp_path):
    path = tmp_path / "config.yaml"
    for text in ("backend: api\n", DEFAULT_CONFIG_TEXT):
        path.write_text(text, encoding="utf-8")
        config = load_config(path)
        assert (config.model, config.agy_model, config.gemini_model) == (AUTO,) * 3
        assert config.cli_model == "sonnet"


def test_saved_ids_are_kept(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("backend: agy\nagy_model: pinned-1\n", encoding="utf-8")
    assert load_config(path).active_model == "pinned-1"


@pytest.mark.parametrize("module", ["config", "llm", "model_catalog", "onboarding", "doctor"])
def test_no_versioned_model_id_in_the_source(module):
    source = Path(model_catalog.__file__).with_name(f"{module}.py").read_text("utf-8")
    assert not re.findall(r"(?:claude-(?:opus|sonnet|haiku)|gemini)-\d[\w.-]*", source)


# --- doctor and onboarding ------------------------------------------------

@pytest.mark.parametrize("backend, env", [("api", "ANTHROPIC_API_KEY"),
                                          ("gemini", "GEMINI_API_KEY")])
def test_doctor_reports_auto_without_looking_it_up(monkeypatch, backend, env):
    monkeypatch.setattr(model_catalog, "_load", lambda *a: pytest.fail("looked up"))
    assert doctor.check_backend(Config(backend=backend))[0][0] == doctor.FAIL
    monkeypatch.setenv(env, "k")
    status, label, detail = doctor.check_backend(Config(backend=backend))[0]
    assert status == doctor.OK and backend in label and "auto" in detail


def test_doctor_rejects_an_unknown_backend():
    status, _, detail = doctor.check_backend(Config(backend="gpt"))[0]
    assert status == doctor.FAIL and "unknown" in detail


def test_onboarding_selects_a_backend_given_by_alias():
    chosen = [b["id"] for b in onboarding.detect_backends(Config(backend="agy")) if b["selected"]]
    assert chosen == ["antigravity"]
