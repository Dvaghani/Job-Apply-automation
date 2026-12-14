"""Onboarding, writing settings, and the cover-letter editor."""

from __future__ import annotations

import io
import json

import pytest

from jobpipe import db, onboarding, web, writing
from jobpipe.config import Config, ensure_config
from jobpipe.models import STATUS_APPROVED, Job
from jobpipe.tailor import build_prompt
from jobpipe.resume import load as load_resume

RESUME = {
    "basics": {"name": "Ada Lovelace", "label": "Backend Engineer",
               "email": "ada@example.com", "phone": "+1 555 0100",
               "summary": "Backend engineer, 6 years.",
               "location": {"city": "Toronto"},
               "profiles": [{"network": "GitHub", "url": "https://github.com/ada"}]},
    "work": [{"name": "Acme", "position": "Senior Backend Engineer",
              "startDate": "2022-03", "endDate": "",
              "highlights": ["Built a ledger handling 2,000,000 transactions a day."]}],
    "education": [{"institution": "UoT", "area": "CS", "studyType": "BSc",
                   "endDate": "2019-05"}],
    "skills": [{"name": "Languages", "keywords": ["Python", "Go"]}],
    "projects": [], "languages": [{"language": "English", "fluency": "C1"}],
}


@pytest.fixture
def config(tmp_path):
    return Config(
        db_path=str(tmp_path / "jobs.db"), path=str(tmp_path / "config.yaml"),
        resume_path=str(tmp_path / "resume.json"),
        profile_path=str(tmp_path / "profile.md"),
        applicant_path=str(tmp_path / "applicant.yaml"),
        writing_path=str(tmp_path / "writing.json"),
        output_dir=str(tmp_path / "applications"),
        backend="claude-cli",
    )


@pytest.fixture
def client(config):
    app = web.create_app(config, token="t")
    app.config["TESTING"] = True
    return app.test_client()


class FakeBackend:
    name = "fake"

    def complete(self, system, prompt, model_cls, max_tokens=8000):
        return model_cls.model_validate(RESUME)


# -- writing settings ------------------------------------------------------

def test_default_writing_needs_no_input_and_is_human():
    block = writing.prompt_block(writing.WritingSettings())
    assert "I am excited/passionate" in block  # named as banned
    assert "Natural and human" in block


def test_scopes_are_spelled_out_to_the_model():
    s = writing.WritingSettings(
        system_prompt="Short sentences.", system_prompt_scope="cover",
        stories="The Friday camera bug.", stories_scope="cover")
    block = writing.prompt_block(s, cover_letter=True)
    assert "ONLY to the cover letter" in block
    assert "ONLY in the cover letter" in block
    # Resume-only generation must not receive cover-only instructions.
    resume_block = writing.prompt_block(s, cover_letter=False)
    assert "Short sentences." not in resume_block
    assert "Friday camera bug" not in resume_block


def test_writing_round_trip(tmp_path):
    path = tmp_path / "writing.json"
    writing.save(path, writing.WritingSettings(
        tone="warm", stories="A story.", stories_scope="both"))
    loaded = writing.load(path)
    assert loaded.tone == "warm" and loaded.stories_scope == "both"
    assert writing.load(tmp_path / "missing.json").tone == "natural"


def test_tailor_prompt_carries_writing_rules(config):
    onboarding.save_resume(config, RESUME)
    resume = load_resume(config.resume_path)
    row = {"company": "Acme", "title": "Engineer", "location": "Berlin",
           "description": "Build things."}
    prompt = build_prompt(resume, row, True, "en", "",
                          writing.WritingSettings(system_prompt="Be brief."))
    assert "Be brief." in prompt and "writing_instructions" in prompt


# -- onboarding ------------------------------------------------------------

def test_fresh_clone_config_is_created(tmp_path):
    config = ensure_config(tmp_path / "config.yaml")
    assert config.first_run and (tmp_path / "config.yaml").exists()
    assert not ensure_config(tmp_path / "config.yaml").first_run


def test_parse_and_save_sets_up_everything(config):
    resume = onboarding.parse_resume_text(FakeBackend(), "Ada Lovelace " * 20)
    result = onboarding.save_resume(config, resume)
    assert result["ok"]
    saved = json.loads(open(config.resume_path).read())
    assert saved["basics"]["name"] == "Ada Lovelace"
    assert "Ada Lovelace" in open(config.profile_path).read()
    assert "ada@example.com" in open(config.applicant_path).read()
    # Re-saving backs the old master up instead of destroying it.
    onboarding.save_resume(config, resume)
    assert (config.resume_path + ".bak")


def test_json_resume_needs_no_model():
    resume = onboarding.parse_resume_text(
        FakeBackend(), json.dumps(RESUME))
    assert resume["work"][0]["name"] == "Acme"


def test_extract_text_rejects_unknown_and_tiny():
    with pytest.raises(onboarding.OnboardingError):
        onboarding.extract_text("resume.exe", b"x" * 200)
    with pytest.raises(onboarding.OnboardingError):
        onboarding.extract_text("resume.txt", b"hi")
    assert "Ada" in onboarding.extract_text(
        "resume.txt", ("Ada Lovelace, backend engineer. " * 10).encode())


def test_detect_backends_reports_all_four(config):
    ids = [b["id"] for b in onboarding.detect_backends(config)]
    assert ids == ["claude-cli", "antigravity", "api", "gemini"]


# -- web surface -----------------------------------------------------------

def test_onboarding_and_profile_pages(client, config):
    assert "Upload" in client.get("/onboarding").get_data(as_text=True)
    assert "No resume yet" in client.get("/profile").get_data(as_text=True)
    onboarding.save_resume(config, RESUME)
    assert "Ada Lovelace" in client.get("/profile").get_data(as_text=True)


def test_first_run_redirects_to_onboarding(client, config):
    config.first_run = True
    response = client.get("/")
    assert response.status_code == 302
    assert "/onboarding" in response.headers["Location"]


def test_writing_settings_api(client, config):
    response = client.post("/api/writing", json={
        "tone": "confident", "system_prompt": "No clichés.",
        "system_prompt_scope": "both", "stories": "My story.",
        "stories_scope": "cover"})
    assert response.status_code == 200
    loaded = writing.load(config.writing_path)
    assert loaded.tone == "confident" and loaded.stories == "My story."


def test_cover_letter_editor_save_and_regenerate(client, config, monkeypatch):
    onboarding.save_resume(config, RESUME)
    conn = db.connect(config.db_path)
    job = Job(source="x", source_id="1", company="Acme", title="Engineer",
              url="https://example.com")
    db.upsert_job(conn, job)
    db.set_status(conn, job.fingerprint(), STATUS_APPROVED)
    conn.commit(); conn.close()
    fp = job.fingerprint()

    page = client.get(f"/cover/{fp}").get_data(as_text=True)
    assert "Cover letter" in page and "Regenerate with AI" in page

    saved = client.post(f"/api/cover/{fp}/save", json={
        "text": "Dear Hiring Team,\n\nI built the ledger.\n\nKind regards,\nAda"})
    assert saved.status_code == 200
    folder = saved.get_json()["folder"]
    assert "I built the ledger" in open(f"{folder}/cover-letter.md").read()
    assert "I built the ledger" in open(f"{folder}/cover-letter.html").read()

    class CoverBackend:
        name = "fake"
        def complete(self, system, prompt, model_cls, max_tokens=8000):
            assert "writing_instructions" in prompt
            return model_cls(cover_letter="Dear team, shorter now. Ada")

    monkeypatch.setattr(onboarding, "backend_for",
                        lambda cfg, bid: (CoverBackend(), "fake"))
    regen = client.post(f"/api/cover/{fp}/regenerate",
                        json={"instruction": "shorter", "current": "long"})
    assert regen.status_code == 200
    assert "shorter now" in regen.get_json()["text"]


def test_upload_parse_endpoint(client, monkeypatch):
    monkeypatch.setattr(onboarding, "backend_for",
                        lambda cfg, bid: (FakeBackend(), "fake"))
    data = {"resume": (io.BytesIO(("Ada Lovelace backend engineer. " * 10).encode()),
                       "resume.txt"), "backend": "claude-cli"}
    response = client.post("/api/onboarding/parse", data=data,
                           content_type="multipart/form-data")
    assert response.status_code == 200
    assert response.get_json()["resume"]["basics"]["name"] == "Ada Lovelace"
