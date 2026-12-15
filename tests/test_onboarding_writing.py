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


def test_a_new_upload_refreshes_what_forms_are_filled_with(config):
    from pathlib import Path

    import yaml

    onboarding.save_resume(config, json.loads(json.dumps(RESUME)))
    applicant = Path(config.applicant_path)
    # Answers and a comment typed in by hand since the first upload.
    applicant.write_text(
        applicant.read_text() + "# my note\nwork_permit: yes\n", encoding="utf-8")
    data = yaml.safe_load(applicant.read_text())
    data_answers = {"answers": {"Notice period?": "1 month"}}
    text = applicant.read_text().replace("answers: {}", "answers:\n  Notice period?: 1 month")
    applicant.write_text(text, encoding="utf-8")

    newer = json.loads(json.dumps(RESUME))
    newer["basics"].update(phone="+49 1 2345", label="Robotics Engineer")
    del newer["basics"]["email"]
    onboarding.save_resume(config, newer)

    fields = yaml.safe_load(applicant.read_text())["fields"]
    assert fields["phone"] == "+49 1 2345" and fields["current_title"] == "Robotics Engineer"
    assert fields["email"] == data["fields"]["email"]  # not in the new one: kept
    after = applicant.read_text()
    assert "# my note" in after and "work_permit: yes" in after
    assert yaml.safe_load(after)["answers"] == data_answers["answers"]
    assert "+1 555 0100" in Path(config.applicant_path + ".bak").read_text()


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


def test_a_custom_tone_and_unused_text_are_saved(client, config):
    """"Don't use" must not cost you what you wrote."""
    response = client.post("/api/writing", json={
        "tone": "custom", "custom_tone": "Dry and factual.",
        "system_prompt": "No clichés.", "system_prompt_scope": "none",
        "stories": "My story.", "stories_scope": "none"})
    assert response.status_code == 200
    loaded = writing.load(config.writing_path)
    assert loaded.tone == "custom" and loaded.custom_tone == "Dry and factual."
    assert loaded.system_prompt == "No clichés."
    assert loaded.system_prompt_scope == loaded.stories_scope == "none"


def test_the_settings_page_offers_every_tone_and_scope(client, config):
    (open(config.path, "w")).close()
    writing.save(config.writing_path, writing.WritingSettings(
        tone="custom", custom_tone="Dry </textarea><b>", stories="S", stories_scope="none"))
    page = client.get("/settings").get_data(as_text=True)
    tones = page.split('id="w-tone"')[1].split("</fieldset>")[0]
    for tone in writing.TONES:
        assert f'value="{tone}"' in tones and f">{tone.capitalize()}</label>" in tones
    assert tones.count("checked") == 1
    assert "checked" in tones.split('value="custom"')[1].split("</label>")[0]
    for text, used in (("w-prompt", "yes"), ("w-stories", "no")):
        use = page.split(f'id="{text}-field"')[1].split("</fieldset>")[0]
        assert ">Don't use</label>" in use
        assert "checked" in use.split(f'value="{used}"')[1].split("</label>")[0]
        options = page.split(f'<select id="{text}-scope"')[1].split("</select>")[0]
        assert [v in options for v in ("both", "cover", "resume")] == [True] * 3
    assert "Dry &lt;/textarea&gt;" in page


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
    assert "Cover letter" in page and "Change with AI" in page

    saved = client.post(f"/api/cover/{fp}/save", json={
        "text": "Dear Hiring Team,\n\nI built the ledger.\n\nKind regards,\nAda"})
    assert saved.status_code == 200
    folder = saved.get_json()["folder"]
    assert "I built the ledger" in open(f"{folder}/.work/cover-letter.md").read()
    assert "I built the ledger" in open(f"{folder}/.work/cover-letter.html").read()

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


def test_writing_save_is_atomic_keeps_permissions_and_cleans_temp_on_failure(
    tmp_path, monkeypatch
):
    import os
    import stat

    path = tmp_path / "writing.json"
    writing.save(path, writing.WritingSettings(tone="warm"))
    path.chmod(0o640)
    writing.save(path, writing.WritingSettings(tone="concise"))
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert writing.load(path).tone == "concise"

    before = path.read_text(encoding="utf-8")
    monkeypatch.setattr(os, "replace", lambda s, d: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        writing.save(path, writing.WritingSettings(tone="confident"))
    assert path.read_text(encoding="utf-8") == before
    assert [p.name for p in tmp_path.iterdir()] == ["writing.json"]


def test_writing_load_backs_up_unparseable_and_unreadable_files(tmp_path):
    import os
    import stat

    path = tmp_path / "writing.json"
    path.write_text("{corrupt", encoding="utf-8")
    path.chmod(0o600)

    loaded = writing.load(path)
    assert loaded == writing.WritingSettings()
    backup = tmp_path / "writing.json.bak"
    assert backup.is_file()
    assert backup.read_text(encoding="utf-8") == "{corrupt"
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600

    # Next save writes valid JSON without destroying the backup of the broken file.
    writing.save(path, writing.WritingSettings(tone="warm"))
    assert writing.load(path).tone == "warm"
    assert backup.read_text(encoding="utf-8") == "{corrupt"

    # Unreadable file (when not root) is moved aside to .bak rather than lost.
    if os.geteuid() != 0:
        unreadable = tmp_path / "locked.json"
        unreadable.write_text('{"tone": "warm"}', encoding="utf-8")
        unreadable.chmod(0o000)
        try:
            assert writing.load(unreadable) == writing.WritingSettings()
            locked_bak = tmp_path / "locked.json.bak"
            assert locked_bak.exists()
            locked_bak.chmod(0o600)
            assert locked_bak.read_text(encoding="utf-8") == '{"tone": "warm"}'
        finally:
            for p in (unreadable, tmp_path / "locked.json.bak"):
                if p.exists():
                    p.chmod(0o600)


def test_onboarding_save_is_atomic_keeps_permissions_and_cleans_temp_on_failure(
    config, monkeypatch
):
    import os
    import stat
    from pathlib import Path

    onboarding.save_resume(config, RESUME)
    resume_path = Path(config.resume_path)
    profile_path = Path(config.profile_path)
    resume_path.chmod(0o640)
    profile_path.chmod(0o600)

    onboarding.save_resume(config, RESUME)
    assert stat.S_IMODE(resume_path.stat().st_mode) == 0o640
    assert stat.S_IMODE(resume_path.with_suffix(".json.bak").stat().st_mode) == 0o640
    assert stat.S_IMODE(profile_path.stat().st_mode) == 0o600

    before = resume_path.read_text(encoding="utf-8")
    monkeypatch.setattr(os, "replace", lambda s, d: (_ for _ in ()).throw(OSError("boom")))
    with pytest.raises(OSError, match="boom"):
        onboarding.save_resume(config, RESUME)
    assert resume_path.read_text(encoding="utf-8") == before
    assert not list(resume_path.parent.glob("*.tmp"))


def test_interests_survive_saving_and_a_new_upload_without_any(client, config, monkeypatch):
    mine = [{"name": "Wandern & Fußball", "keywords": []}]
    onboarding.save_resume(config, {**RESUME, "interests": mine})
    assert json.loads(open(config.resume_path, encoding="utf-8").read())["interests"] == mine

    def upload(found):
        monkeypatch.setattr(onboarding, "backend_for", lambda cfg, bid: (object(), "fake"))
        monkeypatch.setattr(onboarding, "parse_resume_text",
                            lambda backend, text: {**RESUME, "interests": found})
        reply = client.post("/api/onboarding/parse", json={"text": "a resume"})
        return reply.get_json()["resume"]["interests"]

    assert upload([]) == mine
    assert upload([{"name": "Chess"}]) == [{"name": "Chess"}]
    # Cleared on the review page means cleared.
    onboarding.save_resume(config, {**RESUME, "interests": []})
    assert upload([]) == []


def test_the_first_upload_has_no_interests_to_keep(config):
    assert onboarding.keep_interests(config, {"interests": []}) == {"interests": []}
