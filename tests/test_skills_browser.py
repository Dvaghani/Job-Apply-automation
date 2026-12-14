"""The skills dialog, in a real browser."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from jobpipe import db, web
from jobpipe.config import Config
from jobpipe.models import STATUS_APPROVED, Job

pytest.importorskip("playwright.sync_api")


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright

    from jobpipe.autofill import launch_chromium

    with sync_playwright() as p:
        try:
            browser = launch_chromium(p, headless=True)
        except Exception as exc:  # no usable browser in this environment
            pytest.skip(f"chromium unavailable: {str(exc)[:80]}")
        yield browser
        browser.close()


class Backend:
    def __init__(self):
        self.release = threading.Event()
        self.release.set()
        self.error = None

    def complete(self, system, prompt, model_cls, max_tokens=0):
        self.release.wait(10)
        if self.error:
            raise self.error
        return model_cls.model_validate({"missing": [
            {"name": "Docker", "importance": "required"},
            {"name": "<b>Rust</b>", "closest": "C++ & <i>C</i>"},
        ]})


@pytest.fixture
def served(tmp_path, browser, monkeypatch):
    from werkzeug.serving import make_server

    (tmp_path / "resume.json").write_text(json.dumps({
        "work": [{"name": "A", "position": "E", "highlights": ["Built it in C++."]}]}))
    config = Config(db_path=str(tmp_path / "jobs.db"), path=str(tmp_path / "config.yaml"),
                    resume_path=str(tmp_path / "resume.json"))
    job = Job(source="manual", source_id="1", company="Globex", title="Engineer",
              url="https://x.example/1", description="Docker and <b>Rust</b> wanted.")
    fp = job.fingerprint()
    conn = db.connect(config.db_path)
    db.upsert_job(conn, job)
    db.set_status(conn, fp, STATUS_APPROVED)
    conn.commit()

    backend, calls = Backend(), []
    task = {"id": "t", "label": "Tailor", "running": False, "returncode": 0, "elapsed": 1.0,
            "output": "", "cursor": 0, "interactive": False, "command": "tailor"}
    fake = SimpleNamespace(state=lambda cursor=0: task, running=False)
    runner = SimpleNamespace(
        start=lambda command, options=None: calls.append((command, options)) or fake,
        get=lambda task_id: fake, current=lambda: None)
    monkeypatch.setattr(web.llm, "build", lambda cfg: backend)
    server = make_server("127.0.0.1", 0, web.create_app(config, runner=runner, token="t"),
                         threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    page = browser.new_page()
    page.set_default_timeout(5000)
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(f"http://127.0.0.1:{server.server_port}/")
    yield SimpleNamespace(
        page=page, backend=backend, calls=calls,
        chosen=lambda: json.loads(db.get(conn, fp)["extra_skills"] or "[]"))
    backend.release.set()
    page.close()
    server.shutdown()
    thread.join(5)
    server.server_close()
    conn.close()
    assert errors == []


def open_dialog(page):
    if not page.is_checked("#tailor-skills"):
        page.check("#tailor-skills")
    page.click('button[data-cmd="tailor"][data-job]')
    page.wait_for_selector("#skills[open]")


def test_skills_picker_is_off_by_default_and_tailor_starts_immediately(served):
    page = served.page
    assert not page.is_checked("#tailor-skills")
    page.click('button[data-cmd="tailor"][data-job]')
    page.wait_for_function("document.querySelectorAll('#skills[open]').length === 0")
    assert [command for command, _ in served.calls] == ["tailor"]


def test_ticked_and_typed_skills_are_saved_before_tailoring_starts(served):
    page = served.page
    open_dialog(page)
    # Local 0-token suggestions appear immediately without calling the AI backend.
    page.wait_for_selector("#skills-list input")
    assert "0 tokens" in page.inner_text("#skills-status")
    # Clicking "Ask AI for more" fetches the AI suggestions.
    page.click("#skills-again")
    page.wait_for_function("document.getElementById('skills-list').innerText.includes('<b>Rust</b>')")
    boxes = page.locator("#skills-list input")
    assert boxes.count() == 2 and page.locator("#skills-list :checked").count() == 0
    assert "<b>Rust</b>" in page.inner_text("#skills-list")  # shown, not rendered
    assert page.inner_text("#skills-go") == "Tailor without adding skills"
    boxes.first.check()
    page.fill("#skills-own", "ROS 2, docker")
    page.press("#skills-own", "Enter")
    assert page.inner_text("#skills-go") == "Tailor with 2 added skills"
    assert served.calls == []  # Enter added them and started nothing
    page.fill("#skills-own", "Yocto")
    page.click("#skills-go")  # typed but never added: still meant
    page.wait_for_selector("#skills", state="hidden")
    assert served.chosen() == ["Docker", "ROS 2", "Yocto"]
    assert [command for command, _ in served.calls] == ["tailor"]

    open_dialog(page)
    page.wait_for_selector("#skills-list :checked")
    page.click('#skills-chips button[data-skill="Yocto"]')
    page.click("#skills-go")
    page.wait_for_selector("#skills", state="hidden")
    assert served.chosen() == ["Docker", "ROS 2"]


def test_tailoring_does_not_wait_for_the_suggestions(served):
    served.backend.release.clear()
    page = served.page
    open_dialog(page)
    page.wait_for_function("!document.getElementById('skills-go').disabled")
    page.click("#skills-again")
    assert "Comparing" in page.inner_text("#skills-status")
    page.click("#skills-go")
    page.wait_for_selector("#skills", state="hidden")
    assert len(served.calls) == 1


def test_a_failed_suggestion_leaves_the_box_usable(served):
    from jobpipe.llm import LLMError

    served.backend.error = LLMError("signed out")
    page = served.page
    open_dialog(page)
    page.wait_for_function("!document.getElementById('skills-go').disabled")
    page.click("#skills-again")
    page.wait_for_function(
        "document.getElementById('skills-status').textContent.includes('signed out')")
    page.fill("#skills-own", "Docker")
    page.click("#skills-go")
    page.wait_for_selector("#skills", state="hidden")
    assert served.chosen() == ["Docker"]


def test_cancel_starts_nothing(served):
    page = served.page
    open_dialog(page)
    page.locator("#skills-list input").first.check()
    page.click("#skills-cancel")
    assert page.locator("#skills").is_hidden()
    assert served.calls == [] and served.chosen() == []
