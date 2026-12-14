"""The cover letter editor, in a real browser."""

from __future__ import annotations

import json
import threading

import pytest

from jobpipe import db, onboarding, tailor, web
from jobpipe.config import Config
from jobpipe.models import Job
from jobpipe.resume import load

pytest.importorskip("playwright.sync_api")


@pytest.fixture
def editor(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright
    from werkzeug.serving import make_server

    from jobpipe.autofill import launch_chromium

    for name in ("resume.json", "resume.de.json"):
        (tmp_path / name).write_text(json.dumps({
            "basics": {"name": "Ada"},
            "work": [{"name": "A", "position": "E", "highlights": ["Built it."]}]}))
    config = Config(db_path=str(tmp_path / "jobs.db"), path=str(tmp_path / "config.yaml"),
                    resume_path=str(tmp_path / "resume.json"))
    conn = db.connect(config.db_path)
    job = Job(source="m", source_id="1", company="Globex", title="Eng", url="https://x.example/1")
    fp, directory = job.fingerprint(), tmp_path / "applications" / "globex-eng"
    db.upsert_job(conn, job)

    def pdf(html, target):
        target.write_bytes(b"%PDF")
        return target, 1

    monkeypatch.setattr(tailor, "write_pdf", pdf)
    tailor.write_cover_letter(
        directory, load(config.resume_path), "Sehr geehrtes Team,\n\nmein Brief.",
        db.get(conn, fp), "de")
    db.mark_tailored(conn, fp, str(directory))
    conn.commit()
    conn.close()

    prompts = []

    class Backend:
        def complete(self, system, prompt, model_cls, max_tokens=0):
            prompts.append(prompt)
            return model_cls(cover_letter="Neuer Brief")

    monkeypatch.setattr(onboarding, "backend_for", lambda cfg, name: (Backend(), "fake"))
    server = make_server("127.0.0.1", 0, web.create_app(config, runner=object(), token="t"),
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
            page.set_default_timeout(5000)
            page.goto(f"http://127.0.0.1:{server.server_port}/cover/{fp}")
            yield page, prompts, directory
            browser.close()
    finally:
        server.shutdown()
        thread.join(5)
        server.server_close()


def written(page):
    page.wait_for_function("document.getElementById('text').value === 'Neuer Brief'")


def test_the_made_letter_is_there_to_edit_and_save(editor):
    page, prompts, directory = editor
    assert page.input_value("#text") == "Sehr geehrtes Team,\n\nmein Brief."
    assert "mein Brief." in page.inner_text("#preview")
    assert page.input_value("#language") == "de"
    page.fill("#text", "Von mir geändert")
    assert page.inner_text("#preview") == "Von mir geändert"
    page.click("#save")
    page.wait_for_function("document.getElementById('msg').textContent.includes('cover.pdf')")
    assert (directory / ".work" / "cover-letter.de.md").read_text(encoding="utf-8") == (
        "Von mir geändert\n")
    assert prompts == []  # opening, editing and saving never call the AI


def test_changing_keeps_the_letter_and_from_scratch_ignores_it(editor):
    page, prompts, _ = editor
    page.click("#regen")
    assert "what to change" in page.inner_text("#err") and prompts == []
    page.fill("#instruction", "shorter")
    page.click("#regen")
    written(page)
    assert "mein Brief." in prompts[0] and "shorter" in prompts[0]
    assert page.inner_text("#preview") == "Neuer Brief"

    page.reload()  # nothing was saved yet
    assert "mein Brief." in page.input_value("#text")
    page.click("#scratch")
    written(page)
    assert "mein Brief." not in prompts[1]
