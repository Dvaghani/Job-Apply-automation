"""The dashboard's job list in a real browser: picking jobs, and live results."""

from __future__ import annotations

import threading

import pytest

from jobpipe import db, web
from jobpipe.config import Config
from jobpipe.models import manual_job
from jobpipe.tasks import COMMANDS

pytest.importorskip("playwright.sync_api")


class Task:
    def __init__(self, command):
        self.id, self.command, self.label = "t1", command, COMMANDS[command].label
        self.lane, self.running, self.elapsed = COMMANDS[command].lane, True, 1.0

    def state(self, cursor=0):
        return {"id": self.id, "command": self.command, "label": self.label,
                "argv": [self.command], "interactive": False, "lane": self.lane,
                "running": self.running, "returncode": None if self.running else 0,
                "elapsed": 1.0, "output": "", "cursor": 0}


class Runner:
    def __init__(self):
        self.calls, self.task = [], None

    def start(self, command, options=None):
        self.calls.append((command, options))
        self.task = Task(command)
        return self.task

    def get(self, task_id):
        return self.task

    def current(self, lane=None):
        return self.task if self.task and self.task.running else None

    def running_tasks(self):
        return [self.task] if self.task and self.task.running else []


@pytest.fixture
def dashboard(tmp_path):
    from playwright.sync_api import sync_playwright
    from werkzeug.serving import make_server

    from jobpipe.autofill import launch_chromium

    config = Config(db_path=str(tmp_path / "jobs.db"), path=str(tmp_path / "config.yaml"),
                    output_dir=str(tmp_path / "applications"))
    conn = db.connect(config.db_path)
    fps = []
    for title in ("Embedded Engineer", "Test Engineer", "Data Engineer"):
        job = manual_job(title=title, description="x", company="Acme")
        db.add_manual(conn, job)
        fps.append(job.fingerprint())
    conn.commit()
    runner = Runner()
    server = make_server("127.0.0.1", 0, web.create_app(config, runner=runner, token="t"),
                         threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as p:
            try:
                browser = launch_chromium(p, headless=True)
            except Exception as exc:  # no usable browser in this environment
                pytest.skip(f"chromium unavailable: {str(exc)[:80]}")
            page = browser.new_page()
            page.set_default_timeout(8000)
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            yield page, runner, conn, fps, tmp_path
            browser.close()
    finally:
        server.shutdown()
        thread.join(5)
        server.server_close()


def test_only_the_ticked_jobs_are_tailored(dashboard):
    page, runner, _, fps, _ = dashboard
    page.check(f'input.pick[data-job="{fps[0]}"]')
    page.check(f'input.pick[data-job="{fps[2]}"]')
    assert page.inner_text("#tailor-picked") == "Tailor selected (2)"
    page.click("#tailor-picked")
    page.wait_for_function("document.getElementById('tailor-picked').disabled")
    command, options = runner.calls[0]
    assert command == "tailor" and sorted(options["jobs"]) == sorted([fps[0], fps[2]])


def test_nothing_ticked_starts_nothing(dashboard):
    page, runner, *_ = dashboard
    page.click("#tailor-picked")
    assert "Tick the jobs" in page.inner_text("body")
    assert runner.calls == []


def test_a_finished_job_shows_while_the_run_goes_on(dashboard):
    page, runner, conn, fps, tmp_path = dashboard
    page.click("#pick-all")
    page.click("#tailor-picked")
    page.wait_for_function("document.getElementById('tailor-picked').disabled")
    folder = tmp_path / "applications" / "acme"
    folder.mkdir(parents=True)
    db.mark_tailored(conn, fps[1], str(folder))
    conn.commit()
    card = page.locator(".job.fresh")
    card.wait_for()
    assert "Test Engineer" in card.inner_text() and "just tailored" in card.inner_text()
    assert runner.task.running            # the batch is still going
    assert page.locator(".job.fresh").count() == 1
