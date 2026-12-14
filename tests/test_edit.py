"""Changing a tailored resume without the model: skills, text, rejecting."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from jobpipe import db, llm, tailor, web
from jobpipe.config import Config
from jobpipe.models import Job
from jobpipe.resume import load

MASTER = {
    "basics": {"name": "Ada Lovelace", "summary": "Master summary."},
    "work": [
        {"name": "Acme", "position": "Engineer", "startDate": "2022-03",
         "highlights": ["Built tools in C++.", "Cut costs by 30%."]},
        {"name": "Initech", "position": "Intern", "highlights": ["Wrote tests."]}],
    "projects": [{"name": "Tutor", "highlights": ["Voice app."]},
                 {"name": "Parser", "highlights": ["Reads logs."]}],
    "skills": [{"name": "Languages", "keywords": ["Python", "C++"]}],
}


def tailored():
    def bullet(index, text):
        return {"source_index": index, "text": text}

    return tailor.Tailoring.model_validate({
        "summary": "Tailored summary.", "selected_skills": ["C++", "Python"],
        "roles": [{"role_index": 0, "bullets": [bullet(1, "Saved 30%."), bullet(0, "C++ tools.")]},
                  {"role_index": 1, "bullets": [bullet(0, "Tested.")]}],
        "projects": [{"project_index": 1, "bullets": [bullet(0, "Log parser.")]},
                     {"project_index": 0, "bullets": [bullet(0, "Voice tutor.")]}],
        "cover_letter": "Dear team."})


@pytest.fixture
def job(tmp_path, monkeypatch):
    """A job tailored in English, then German (German on top), and no model."""
    def no_model(*args, **kwargs):
        raise AssertionError("the model was asked")

    def pdf(source, target=None):
        target = target or source.with_suffix(".pdf")
        target.write_bytes(b"%PDF-1.4\n" + source.read_bytes())
        return target, 1

    monkeypatch.setattr(llm, "build", no_model)
    monkeypatch.setattr(tailor, "write_latex_pdf", pdf)
    monkeypatch.setattr(tailor, "write_pdf", pdf)
    for name in ("resume.json", "resume.de.json"):
        (tmp_path / name).write_text(json.dumps(MASTER), encoding="utf-8")
    config = Config(
        db_path=str(tmp_path / "jobs.db"), path=str(tmp_path / "config.yaml"),
        resume_path=str(tmp_path / "resume.json"), output_dir=str(tmp_path / "applications"))
    conn = db.connect(config.db_path)
    posting = Job(source="m", source_id="1", company="Globex", title="Eng",
                  url="https://x.example/1", description="We need Docker and Python.")
    fp = posting.fingerprint()
    db.upsert_job(conn, posting)
    db.set_status(conn, fp, "approved")
    directory = tailor.output_dir(config.output_dir, db.get(conn, fp))
    for language in ("en", "de"):
        master = load(config.resume_path)
        tailor.write_outputs(directory, master, tailor.complete_from_master(master, tailored()),
                             db.get(conn, fp), [], language)
    db.mark_tailored(conn, fp, str(directory))
    conn.commit()
    running = SimpleNamespace(task=None)
    app = web.create_app(
        config, runner=SimpleNamespace(current=lambda: running.task), token="t")

    def tex(language="de"):
        """The body of the resume's LaTeX."""
        name = f"resume{'.de' if language == 'de' else ''}.tex"
        return (directory / ".work" / name).read_text(encoding="utf-8").split(r"\begin{document}")[1]

    yield SimpleNamespace(
        app=app, client=app.test_client(), config=config, conn=conn, fp=fp, tex=tex,
        directory=directory, running=running)
    conn.close()


def form(**changes):
    def bullet(source, text):
        return {"source": source, "text": text}

    return {
        "language": "de", "summary": "My own words.", "skills": ["Python", "Kubernetes"],
        "roles": [{"index": 0, "bullets": [bullet(0, "C++ tools."), bullet(-1, "Led 12 people.")]},
                  {"index": 1, "bullets": []}],
        "projects": [{"index": 0, "bullets": [bullet(0, "Voice\n tutor.")]}], **changes}


# -- skills ---------------------------------------------------------------------


def test_skills_are_added_to_and_taken_from_a_finished_resume(job):
    before = job.tex()
    url = f"/api/skills/{job.fp}"
    reply = job.client.post(url, json={"skills": ["Docker", "python"]}).get_json()
    assert reply["rebuilt"] and reply["pdf"]
    for language in ("en", "de"):
        assert "Docker" in job.tex(language)
    assert b"Docker" in (job.directory / "resume.pdf").read_bytes()
    assert "Docker" in (job.directory / "notes.md").read_text(encoding="utf-8")
    assert (job.directory / ".work" / "shown-language").read_text().strip() == "de"
    assert (job.directory / ".work" / "cover-letter.de.md").read_text().strip() == "Dear team."

    job.client.post(url, json={"skills": []})
    assert job.tex() == before  # nothing else was touched


def test_the_skills_wait_while_a_resume_is_being_tailored(job):
    job.running.task = SimpleNamespace(command="tailor")
    reply = job.client.post(f"/api/skills/{job.fp}", json={"skills": ["Docker"]})
    assert reply.status_code == 400 and "being tailored" in reply.get_json()["error"]
    assert db.get(job.conn, job.fp)["extra_skills"] is None


# -- text -----------------------------------------------------------------------


def test_an_edited_resume_prints_exactly_what_was_kept(job):
    english = job.tex("en")
    reply = job.client.post(f"/api/resume/{job.fp}/save", json=form()).get_json()
    assert reply["ok"] and reply["pdf"]
    text = job.tex()
    for shown in ("My own words.", "Led 12 people.", "Voice tutor.", "Kubernetes"):
        assert shown in text
    # What was taken out is not put back: a line, a job, a project, a skill.
    for gone in ("Saved 30", "Initech", "Parser", "Tailored summary", "Python • C++"):
        assert gone not in text
    assert job.tex("en") == english
    # The candidate's own claim is pointed out, once, and not as an error.
    assert [c for c in reply["check"] if "you wrote" in c and "12" in c]
    assert json.loads(db.get(job.conn, job.fp)["extra_skills"]) == ["Kubernetes"]


def test_edits_survive_a_rerender_and_added_skills(job):
    job.client.post(f"/api/resume/{job.fp}/save", json=form())
    edited = job.tex()
    assert tailor.rerender(job.config, job.conn, [job.fp])["rerendered"] == 1
    assert job.tex() == edited
    job.client.post(f"/api/skills/{job.fp}", json={"skills": ["Kubernetes", "Docker"]})
    assert "Docker" in job.tex() and "Led 12 people." in job.tex() and "Initech" not in job.tex()


def test_every_project_and_the_summary_can_be_left_out(job):
    job.client.post(f"/api/resume/{job.fp}/save", json=form(projects=[], summary=""))
    text = job.tex()
    assert "Tutor" not in text and "Parser" not in text and "Master summary" not in text


@pytest.mark.parametrize("change", [
    {"roles": []}, {"roles": [{"index": 9, "bullets": []}]}, {"language": "fr"},
    {"roles": [{"index": 0, "bullets": [{"source": 7, "text": "x"}]}]},
    {"summary": "x" * 2001}, {"skills": "Docker"}, {"projects": [{"index": -1, "bullets": []}]},
])
def test_an_unusable_edit_changes_nothing(job, change):
    before = job.tex()
    reply = job.client.post(f"/api/resume/{job.fp}/save", json=form(**change))
    assert reply.status_code == 400 and reply.get_json()["error"]
    assert job.tex() == before


def test_a_changed_profile_is_not_printed_under_the_wrong_job(job):
    master = {**MASTER, "work": MASTER["work"][::-1]}
    Path(job.config.resume_for("de")).write_text(json.dumps(master), encoding="utf-8")
    reply = job.client.post(f"/api/resume/{job.fp}/save", json=form())
    assert reply.status_code == 400 and "Tailor the job again" in reply.get_json()["error"]
    assert "Tailor the job again" in job.client.get(f"/resume/{job.fp}").get_data(as_text=True)
    assert job.client.post(f"/api/skills/{job.fp}", json={"skills": ["X"]}).status_code == 400


def test_the_editor_of_a_job_without_a_resume_says_so(job):
    db.clear_tailored(job.conn, job.fp)
    job.conn.commit()
    page = job.client.get(f"/resume/{job.fp}")
    assert page.status_code == 200 and b"no tailored resume" in page.data
    assert job.client.get("/resume/nope").status_code == 404
    assert job.client.post("/api/resume/nope/save", json=form()).status_code == 404


# -- rejecting --------------------------------------------------------------------


@pytest.mark.parametrize("status, offered", [
    ("new", True), ("below", True), ("rejected", False)])
def test_an_undecided_job_can_be_rejected_where_it_is_listed(job, status, offered):
    db.set_status(job.conn, job.fp, "scored" if status == "below" else status)
    if status == "below":
        job.conn.execute("UPDATE jobs SET score = 1")
    job.conn.commit()
    page = job.client.get(f"/review?status={status}").get_data(as_text=True)
    assert "Globex" in page and ('value="reject"' in page) is offered
    if offered:
        reply = job.client.post(
            f"/decide/{job.fp}", data={"action": "reject", "from": status, "next": "abc"})
        assert reply.headers["Location"] == f"/review?status={status}#job-abc"
        assert db.get(job.conn, job.fp)["status"] == "rejected"


# -- in a browser -------------------------------------------------------------------


@pytest.fixture
def page(job):
    pytest.importorskip("playwright.sync_api")
    import threading

    from playwright.sync_api import sync_playwright
    from werkzeug.serving import make_server

    from jobpipe.autofill import launch_chromium

    server = make_server("127.0.0.1", 0, job.app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    errors: list[str] = []
    try:
        with sync_playwright() as p:
            try:
                browser = launch_chromium(p, headless=True)
            except Exception as exc:  # no usable browser in this environment
                pytest.skip(f"chromium unavailable: {str(exc)[:80]}")
            view = browser.new_page(base_url=f"http://127.0.0.1:{server.server_port}")
            view.set_default_timeout(5000)
            view.on("pageerror", lambda exc: errors.append(str(exc)))
            yield view
            browser.close()
    finally:
        server.shutdown()
        thread.join(5)
        server.server_close()
    assert errors == []


def test_the_dashboard_adds_skills_after_tailoring(job, page):
    page.goto("/")
    page.click("button.skills-open")
    page.wait_for_selector("#skills-list input")
    page.locator("#skills-list input").first.check()  # Docker, from the posting
    page.fill("#skills-own", "ROS 2")  # typed but never added: still meant
    page.click("#skills-go")
    page.wait_for_selector("#skills", state="hidden")
    assert "Docker" in job.tex() and "ROS 2" in job.tex()
    page.click("button.skills-open")
    page.wait_for_selector("#skills-list :checked")
    page.click('#skills-chips button[data-skill="ROS 2"]')
    page.click("#skills-go")
    page.wait_for_selector("#skills", state="hidden")
    assert "Docker" in job.tex() and "ROS 2" not in job.tex()


def test_cancelling_the_skills_changes_nothing(job, page):
    before = job.tex()
    page.goto("/")
    page.click("button.skills-open")
    page.fill("#skills-own", "<b>Rust</b>")
    page.press("#skills-own", "Enter")
    assert "<b>Rust</b>" in page.inner_text("#skills-chips")  # shown, not rendered
    page.click("#skills-cancel")
    assert page.locator("#skills").is_hidden() and job.tex() == before
    assert db.get(job.conn, job.fp)["extra_skills"] is None


def test_the_dashboard_rejects_a_job(job, page):
    page.goto("/")
    page.click('button[data-action="reject"]')
    page.wait_for_function("!document.querySelector('#approved .job')")
    assert db.get(job.conn, job.fp)["status"] == "rejected"


def test_tailoring_again_asks_first(job, page):
    asked = []
    page.on("dialog", lambda d: (asked.append(d.message), d.dismiss()))
    page.goto("/")
    page.click('button[data-cmd="tailor"][data-job]')
    assert "what you edited" in asked[0]


def test_the_editor_changes_the_resume(job, page):
    page.goto(f"/resume/{job.fp}")
    assert page.input_value("#summary") == "Tailored summary."
    page.fill("#summary", "Written by me.")
    acme = page.locator("#roles .entry").first
    assert acme.locator("textarea").first.input_value() == "Saved 30%."
    acme.locator('[data-do="up"]').nth(1).click()
    acme.locator('[data-do="add"]').click()
    acme.locator("textarea").last.fill("A new line.")
    page.locator('#projects .entry:has-text("Parser") [data-do="remove"]').click()
    assert page.locator("#projects .gone:visible").count() == 1
    page.locator('#skills input[value="C++"]').uncheck()
    page.fill("#own", "CI/CD (GitHub Actions, GitLab CI), Docker")
    page.click("#save")
    page.wait_for_function("document.getElementById('msg').textContent.includes('Saved ✓')")
    text = job.tex()
    assert text.index("C++ tools.") < text.index("Saved 30") < text.index("A new line.")
    assert "Written by me." in text and "Parser" not in text
    assert "CI/CD (GitHub Actions, GitLab CI) • Docker" in text
    page.goto(f"/resume/{job.fp}")
    assert page.input_value("#summary") == "Written by me."
    assert page.locator('#skills input[value="Docker"]').is_checked()
    assert not page.locator('#skills input[value="C++"]').is_checked()
