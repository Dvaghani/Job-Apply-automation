"""Skills offered for a tailored resume: what is suggested, kept and printed."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from jobpipe import db, skills, tailor, web
from jobpipe.config import Config
from jobpipe.models import STATUS_APPROVED, Job
from jobpipe.resume import load
from jobpipe.skills import SkillsError
from jobpipe.tailor import TailoredBullet, TailoredRole, Tailoring

MASTER = {
    "basics": {"name": "Ada Lovelace", "email": "ada@example.com"},
    "work": [{"name": "Acme", "position": "Engineer", "startDate": "2022-03",
              "highlights": ["Built image processing in C++ and OpenCV."]}],
    "skills": [{"name": "Languages", "keywords": ["Python", "C++"]}],
}
POSTING = ("Wir suchen Erfahrung in Bildverarbeitung, Docker und CI/CD. "
           "Programmierung in C und C++. Nice to have: ROS 2, Größenmessung.")


@pytest.fixture
def setup(tmp_path):
    (tmp_path / "resume.json").write_text(json.dumps(MASTER), encoding="utf-8")
    config = Config(
        db_path=str(tmp_path / "jobs.db"), resume_path=str(tmp_path / "resume.json"),
        output_dir=str(tmp_path / "applications"), path=str(tmp_path / "config.yaml"),
        cover_brief_path=str(tmp_path / "none.md"),
    )
    conn = db.connect(config.db_path)
    job = Job(source="manual", source_id="1", company="Globex", title="Vision Engineer",
              url="https://x.example/1", description=POSTING)
    db.upsert_job(conn, job)
    db.set_status(conn, job.fingerprint(), STATUS_APPROVED)
    conn.commit()
    return config, conn, job.fingerprint()


@pytest.mark.parametrize("text, skill, expected", [
    ("C++ and Go", "C", False), ("C/C++", "C", True), ("CI-CD", "ci cd", True),
    ("uses React.", "React", True), ("Golang", "Go", False), ("C#", "C", False),
    ("anything", "", False),
])
def test_a_skill_is_matched_as_a_whole_word(text, skill, expected):
    assert skills.mentions(text, skill) is expected


# -- choosing -----------------------------------------------------------------


def test_chosen_skills_are_trimmed_and_listed_once():
    assert skills.clean([" Docker ", "docker", "", "ROS  2", "Maß\x00"]) == ["Docker", "ROS 2", "Maß"]


@pytest.mark.parametrize("bad", [None, "Docker", [1], ["x" * 61], [f"s{n}" for n in range(31)]])
def test_unusable_choices_are_refused(bad):
    with pytest.raises(SkillsError):
        skills.clean(bad)


def test_unreadable_saved_choices_do_not_stop_tailoring():
    assert skills.chosen({"extra_skills": "{oops", "fingerprint": "f"}) == []
    assert skills.chosen({"fingerprint": "f"}) == []


def test_a_skill_the_master_already_lists_is_not_added_twice(setup):
    resume = load(setup[0].resume_path)
    assert skills.with_skills(resume, ["python"]) is resume
    extended = skills.with_skills(resume, ["Docker", "Python"], "de")
    assert extended.skills[-1] == {"name": "Weitere Kenntnisse", "keywords": ["Docker"]}
    assert len(resume.skills) == 1 and "Docker" not in extended.full_text()


# -- tailoring with them --------------------------------------------------------


def tailoring(bullet="Built image processing in C++.", letter=""):
    return Tailoring(
        roles=[TailoredRole(role_index=0, bullets=[TailoredBullet(source_index=0, text=bullet)])],
        selected_skills=["C++"], cover_letter=letter)


class TailorBackend:
    name = "fake"

    def __init__(self, answer):
        self.answer, self.prompt = answer, ""

    def complete(self, system, prompt, model_cls, max_tokens=0):
        self.prompt = prompt
        return self.answer


@pytest.fixture(autouse=True)
def no_pdf(monkeypatch):
    monkeypatch.setattr(tailor, "write_pdf", lambda *a: (None, 0))
    monkeypatch.setattr(tailor, "write_latex_pdf", lambda *a: (None, 0))


def run(setup, monkeypatch, backend):
    config, conn, fp = setup
    monkeypatch.setattr(tailor.llm, "build", lambda cfg: backend)
    result = tailor.run(config, conn, [fp])
    return result, Path(db.get(conn, fp)["output_dir"])


def test_confirmed_skills_reach_every_document_and_survive_a_rerender(setup, monkeypatch):
    config, conn, fp = setup
    db.save_extra_skills(conn, fp, ["Docker", "Kubernetes"])
    backend = TailorBackend(tailoring(letter="I know Kubernetes."))
    result, folder = run(setup, monkeypatch, backend)
    assert result == {"tailored": 1, "failed": 0, "flagged": 0}
    assert "<confirmed_skills>\nDocker, Kubernetes" in backend.prompt
    for name in (".work/resume.md", ".work/resume.html", ".work/resume.tex", "notes.md"):
        assert "Kubernetes" in (folder / name).read_text(encoding="utf-8"), name

    db.save_extra_skills(conn, fp, [])  # a later change is for the next tailoring
    assert tailor.rerender(config, conn, [fp])["rerendered"] == 1
    assert "Kubernetes" in (folder / ".work" / "resume.tex").read_text(encoding="utf-8")
    assert "No fabrication found" in (folder / "notes.md").read_text(encoding="utf-8")


def test_a_bullet_claiming_to_have_used_a_confirmed_skill_is_flagged(setup, monkeypatch):
    _, conn, fp = setup
    db.save_extra_skills(conn, fp, ["Kubernetes"])
    result, folder = run(setup, monkeypatch, TailorBackend(
        tailoring("Built image processing in C++ on Kubernetes.")))
    assert result["flagged"] == 1
    assert "names Kubernetes" in (folder / "notes.md").read_text(encoding="utf-8")


def test_a_choice_the_master_already_has_is_not_called_an_addition(setup, monkeypatch):
    _, conn, fp = setup
    db.save_extra_skills(conn, fp, ["python", "Docker"])
    _, folder = run(setup, monkeypatch, TailorBackend(tailoring()))
    notes = (folder / "notes.md").read_text(encoding="utf-8")
    assert "- Docker" in notes and "- python" not in notes


def test_without_chosen_skills_nothing_changes(setup, monkeypatch):
    backend = TailorBackend(tailoring())
    _, folder = run(setup, monkeypatch, backend)
    assert "confirmed_skills" not in backend.prompt
    assert "Skills you added" not in (folder / "notes.md").read_text(encoding="utf-8")


# -- over HTTP --------------------------------------------------------------------


@pytest.fixture
def client(setup):
    app = web.create_app(setup[0], runner=object(), token="t")
    return app.test_client()


def test_the_page_gets_suggestions_and_saves_the_choice(setup, client):
    fp = setup[2]
    first = client.get(f"/api/skills/{fp}").get_json()
    assert first["chosen"] == [] and "Docker" in [s["name"] for s in first["suggestions"]]
    saved = client.post(f"/api/skills/{fp}", json={"skills": ["Docker", "ROS 2"]}).get_json()
    # Not tailored yet: kept for when it is.
    assert saved["chosen"] == ["Docker", "ROS 2"] and saved["rebuilt"] is False
    assert client.get(f"/api/skills/{fp}").get_json()["chosen"] == ["Docker", "ROS 2"]


def test_a_posting_without_a_description_has_no_suggestions(setup, client):
    db.set_description(setup[1], setup[2], " ")
    setup[1].commit()
    assert client.get(f"/api/skills/{setup[2]}").get_json()["suggestions"] == []


def test_local_suggestions_are_instant_zero_token_and_respect_word_boundaries(setup):
    config, conn, fp = setup
    resume = load(config.resume_path)
    found = skills.suggest_local(resume, db.get(conn, fp))
    by_name = {s.name: s for s in found}
    assert "Docker" in by_name and by_name["Docker"].importance == "required"
    assert "CI/CD" in by_name and by_name["CI/CD"].importance == "required"
    assert "ROS 2" in by_name and by_name["ROS 2"].importance == "preferred"
    assert "Bildverarbeitung" in by_name and by_name["Bildverarbeitung"].closest == "image processing"
    assert "C++" not in by_name  # already in resume


def test_errors_are_answers_the_page_can_show(setup, client):
    fp = setup[2]
    assert client.post(f"/api/skills/{fp}", json={"skills": "Docker"}).status_code == 400
    assert client.get("/api/skills/nope").status_code == 404
    assert client.post("/api/skills/nope", json={"skills": []}).status_code == 404
    # Missing German master falls back to English for skill matching (tailoring creates it).
    german = client.get(f"/api/skills/{fp}?language=de")
    assert german.status_code == 200
    # No master resume at all still returns a 400 the page can show.
    Path(setup[0].resume_path).unlink()
    missing = client.get(f"/api/skills/{fp}")
    assert missing.status_code == 400 and "Resume not found" in missing.get_json()["error"]


def test_another_site_cannot_change_the_choice(setup, client):
    reply = client.post(f"/api/skills/{setup[2]}", json={"skills": ["X"]},
                        headers={"Origin": "https://evil.example"})
    assert reply.status_code == 403
