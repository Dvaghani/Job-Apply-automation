"""What an application folder shows, and what it keeps out of sight."""

from __future__ import annotations

import json
import os

import pytest

from jobpipe import db, folder, tailor, web
from jobpipe.config import Config
from jobpipe.models import STATUS_APPROVED, Job
from jobpipe.resume import load
from jobpipe.tailor import TailoredBullet, TailoredRole, Tailoring

MASTER = {"basics": {"name": "Ada"},
          "work": [{"name": "Acme", "position": "Eng", "highlights": ["Built it in Python."]}]}


def top(directory):
    return sorted(p.name for p in directory.iterdir())


@pytest.fixture
def app(tmp_path, monkeypatch):
    for name in ("resume.json", "resume.de.json"):
        (tmp_path / name).write_text(json.dumps(MASTER), encoding="utf-8")

    def pdf(source, target):
        target.write_bytes(b"%PDF " + source.name.encode())
        return target, 1

    monkeypatch.setattr(tailor, "write_pdf", pdf)
    monkeypatch.setattr(tailor, "write_latex_pdf", lambda tex: pdf(tex, tex.with_suffix(".pdf")))
    config = Config(db_path=str(tmp_path / "jobs.db"), resume_path=str(tmp_path / "resume.json"),
                    output_dir=str(tmp_path / "applications"), path=str(tmp_path / "config.yaml"))
    conn = db.connect(config.db_path)
    job = Job(source="m", source_id="1", company="Globex", title="Engineer", location="Köln",
              url="https://x.example/1", description="We need Größenmessung.\n\n- Python")
    db.upsert_job(conn, job)
    db.set_status(conn, job.fingerprint(), STATUS_APPROVED)
    conn.commit()
    return config, conn, job.fingerprint(), tmp_path / "applications" / "globex-engineer"


def make(app, language, letter="Hello."):
    config, conn, fp, directory = app
    tailoring = Tailoring(cover_letter=letter, selected_skills=[], roles=[TailoredRole(
        role_index=0, bullets=[TailoredBullet(source_index=0, text="Built it in Python.")])])
    tailor.write_outputs(directory, load(config.resume_for(language)), tailoring,
                         db.get(conn, fp), [], language)
    db.mark_tailored(conn, fp, str(directory))
    conn.commit()
    return directory


def client_for(config):
    return web.create_app(config, runner=object(), token="t").test_client()


@pytest.mark.parametrize("language", ["en", "de"])
def test_only_the_two_pdfs_and_the_notes_are_on_top(app, language):
    directory = make(app, language)
    assert top(directory) == [".work", "cover.pdf", "notes.md", "resume.pdf"]
    notes = (directory / "notes.md").read_text(encoding="utf-8")
    assert "Köln" in notes and "https://x.example/1" in notes
    assert notes.endswith("## Job description\n\nWe need Größenmessung.\n\n- Python\n")


def test_a_resume_is_never_left_beside_the_other_languages_letter(app):
    make(app, "de")
    directory = make(app, "en", letter="")
    assert top(directory) == [".work", "notes.md", "resume.pdf"]
    assert (directory / ".work" / "cover-letter.de.md").is_file()


def test_a_failed_render_does_not_leave_the_old_pdf_in_place(app, monkeypatch):
    make(app, "en")
    monkeypatch.setattr(tailor, "write_pdf", lambda html, pdf: (None, 0))
    monkeypatch.setattr(tailor, "write_latex_pdf", lambda tex: (None, 0))
    assert top(make(app, "en")) == [".work", "notes.md"]


def test_the_editor_opens_on_the_letter_that_was_made(app):
    make(app, "de", letter="Sehr geehrte Frau Groß,")
    config, _, fp, directory = app
    client = client_for(config)
    page = client.get(f"/cover/{fp}").get_data(as_text=True)
    assert "Sehr geehrte Frau Groß," in page
    assert '<option value="de" selected>' in page
    assert "Sehr geehrte" not in client.get(f"/cover/{fp}?language=en").get_data(as_text=True)

    saved = client.post(f"/api/cover/{fp}/save", json={"text": "Mein Text", "language": "de"})
    assert "cover.pdf" in saved.get_json()["written"]
    assert "Mein Text" in client.get(f"/cover/{fp}").get_data(as_text=True)
    assert top(directory) == [".work", "cover.pdf", "notes.md", "resume.pdf"]


def test_a_letter_whose_pdf_failed_is_saved_and_says_so(app, monkeypatch):
    make(app, "en")
    config, _, fp, directory = app
    monkeypatch.setattr(tailor, "write_pdf", lambda html, pdf: (None, 0))
    saved = client_for(config).post(f"/api/cover/{fp}/save", json={"text": "New"})
    assert "cover.pdf" not in saved.get_json()["written"]
    assert not (directory / "cover.pdf").exists()
    assert (directory / ".work" / "cover-letter.md").read_text() == "New\n"


def test_an_older_folder_is_sorted_without_losing_anything(tmp_path):
    names = ["resume.pdf", "resume.md", "resume.de.pdf", "resume.de.tex", "cover-letter.de.pdf",
             "cover-letter.de.md", "NOTES.md", "NOTES.de.md", "tailoring.de.json", "photo.jpg"]
    for n, name in enumerate(names + ["my own file.txt"]):
        (tmp_path / name).write_text(name)
        os.utime(tmp_path / name, (1000 + n, 1000 + n))
    assert folder.shown_language(tmp_path) == "de"  # the PDF made last
    assert top(tmp_path) == [".work", "cover.pdf", "my own file.txt", "notes.md", "resume.pdf"]
    assert (tmp_path / "resume.pdf").read_text() == "resume.de.pdf"
    assert {p.name for p in (tmp_path / ".work").iterdir()} == (
        {n.replace("NOTES", "notes") for n in names} | {"shown-language"})


def test_a_folder_without_documents_is_left_alone(tmp_path):
    (tmp_path / "x.txt").write_text("x")
    assert folder.shown_language(tmp_path) == "" and top(tmp_path) == ["x.txt"]
    assert folder.shown_language(tmp_path / "missing") == ""
