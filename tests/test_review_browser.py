"""The review page after an upload, in a real browser."""

from __future__ import annotations

import json
import threading

import pytest

from jobpipe import onboarding, web
from jobpipe.config import Config
from test_resume_fields import FULL

pytest.importorskip("playwright.sync_api")

SKILLS = ["CI/CD (GitHub Actions, GitLab CI)", "Python", "C++"]


@pytest.fixture
def review(tmp_path, monkeypatch):
    """Upload `parsed`, let `edit(page)` change the form, save; the master it wrote."""
    def run(parsed, edit):
        from playwright.sync_api import sync_playwright
        from werkzeug.serving import make_server

        from jobpipe.autofill import launch_chromium

        config = Config(db_path=str(tmp_path / "jobs.db"), path=str(tmp_path / "config.yaml"),
                        resume_path=str(tmp_path / "resume.json"),
                        profile_path=str(tmp_path / "profile.md"),
                        applicant_path=str(tmp_path / "applicant.yaml"))
        monkeypatch.setattr(onboarding, "backend_for", lambda cfg, name: (object(), "fake"))
        monkeypatch.setattr(onboarding, "parse_resume_text", lambda backend, text: parsed)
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
                page.goto(f"http://127.0.0.1:{server.server_port}/onboarding")
                page.evaluate("document.getElementById('paste').value = 'a resume'")
                page.evaluate("document.getElementById('parse-paste').click()")
                edit(page)
                with page.expect_response("**/api/onboarding/save") as saved:
                    page.click("#save")
                assert saved.value.ok
                browser.close()
        finally:
            server.shutdown()
            thread.join(5)
            server.server_close()
        return json.loads((tmp_path / "resume.json").read_text(encoding="utf-8"))

    return run


def test_the_review_page_saves_what_it_shows(review):
    parsed = onboarding.checked({
        "basics": {"name": "Ada"}, "skills": [{"name": "Tools", "keywords": SKILLS}],
        "work": [{"name": "Acme", "position": "Eng", "highlights": ["Built it."]}]})
    master = review(parsed, lambda page: page.fill(
        "#interests", "Hiking\n\nFuture technology (AI, robotics)\n"))
    assert master["skills"][0]["keywords"] == SKILLS
    assert [i["name"] for i in master["interests"]] == [
        "Hiking", "Future technology (AI, robotics)"]


def test_the_review_page_keeps_every_field_and_saves_new_ones(review):
    parsed = onboarding.checked(FULL)

    def edit(page):
        page.fill("#p1-end", "2024")
        page.fill("#p1-links", "https://x.dev\nhttps://y.dev")
        page.fill("#certificates", page.input_value("#certificates") + "\nAWS | Amazon | 2024-03")

    expected = json.loads(json.dumps(parsed))
    expected["projects"][1].update(endDate="2024", url="https://x.dev", links=["https://y.dev"])
    expected["certificates"].append({"name": "AWS", "issuer": "Amazon", "date": "2024-03", "url": ""})
    master = review(parsed, edit)
    assert {k: v for k, v in master.items() if expected.get(k) != v} == {"basics": {
        **expected["basics"], "location": master["basics"]["location"]}}
    assert master["basics"]["location"]["city"] == "Chemnitz"
