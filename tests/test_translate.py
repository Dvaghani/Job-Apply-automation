"""The German master made from the English one, and the editor opening the
letter that was tailored."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from jobpipe import db, folder, onboarding, tailor, translate, web
from jobpipe.config import Config, ConfigError
from jobpipe.models import STATUS_APPROVED, Job
from jobpipe.resume import load as load_resume

RESUME = {
    "basics": {"name": "Ada Lovelace", "label": "Backend Engineer",
               "email": "ada@example.com", "url": "https://ada.dev",
               "summary": "Backend engineer with 6 years in payments.",
               "location": {"city": "Toronto", "country": "Canada"},
               "image": "photo.jpg",
               "profiles": [{"network": "GitHub", "url": "https://github.com/ada"}]},
    "work": [{"name": "Acme", "position": "Senior Backend Engineer",
              "startDate": "2022-03", "endDate": "",
              "highlights": ["Built a ledger handling 2,000,000 transactions a day.",
                             "Cut p99 latency by 40% with Redis."]}],
    "education": [{"institution": "UoT", "area": "CS", "studyType": "BSc",
                   "endDate": "2019-05"}],
    "skills": [{"name": "Languages", "keywords": ["Python", "Go"]}],
    "projects": [{"name": "Ledger CLI", "description": "2024",
                  "url": "https://github.com/ada/ledger", "highlights": ["Open source."]}],
    "languages": [{"language": "English", "fluency": "Native"}],
}

GERMAN = {
    "Backend Engineer": "Backend-Entwicklerin",
    "Backend engineer with 6 years in payments.": "Backend-Entwicklerin mit 6 Jahren im Zahlungsverkehr.",
    "Canada": "Kanada",
    "Senior Backend Engineer": "Senior Backend-Entwicklerin",
    "Built a ledger handling 2,000,000 transactions a day.":
        "Entwicklung eines Hauptbuchs für 2.000.000 Transaktionen pro Tag.",
    "Cut p99 latency by 40% with Redis.": "Senkung der p99-Latenz um 40 % mit Redis.",
    "Languages": "Programmiersprachen",
    "Ledger CLI": "Ledger CLI",
    "Open source.": "Open Source.",
    "English": "Englisch",
    "Native": "Muttersprache",
}


class Translator:
    name = "fake"

    def __init__(self, table=GERMAN):
        self.table = table
        self.calls = 0
        self.seen = []

    def complete(self, system, prompt, model_cls, max_tokens=8000):
        self.calls += 1
        texts = json.loads(prompt[prompt.index("["):])
        self.seen = texts
        return model_cls(texts=[self.table.get(t, t) for t in texts])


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


def write_english(config, data=RESUME):
    Path(config.resume_path).write_text(json.dumps(data), encoding="utf-8")


# -- translating --------------------------------------------------------------

def test_only_visible_text_is_sent_and_the_rest_is_untouched():
    backend = Translator()
    german, kept = translate.translate_resume(backend, RESUME, "de")
    sent = set(backend.seen)
    # Names, contact details, URLs, dates and tool names never go to the model.
    for never in ("Ada Lovelace", "ada@example.com", "https://ada.dev", "Acme",
                  "Toronto", "Python", "2022-03", "UoT", "GitHub", "2024"):
        assert never not in sent
    assert german["basics"]["label"] == "Backend-Entwicklerin"
    assert german["work"][0]["highlights"][1] == "Senkung der p99-Latenz um 40 % mit Redis."
    assert german["skills"][0] == {"name": "Programmiersprachen", "keywords": ["Python", "Go"]}
    assert german["languages"][0] == {"language": "Englisch", "fluency": "Muttersprache"}
    assert german["basics"]["image"] == "photo.jpg"
    assert german["work"][0]["name"] == "Acme"
    assert kept == []
    assert RESUME["basics"]["label"] == "Backend Engineer"  # input left alone


def test_a_translation_that_changes_a_number_keeps_the_english():
    table = dict(GERMAN)
    table["Cut p99 latency by 40% with Redis."] = "Senkung der p99-Latenz um 45 % mit Redis."
    german, kept = translate.translate_resume(Translator(table), RESUME, "de")
    assert german["work"][0]["highlights"][1] == "Cut p99 latency by 40% with Redis."
    assert kept == ["Cut p99 latency by 40% with Redis."]


def test_a_reply_of_the_wrong_length_is_retried_then_refused():
    class Short(Translator):
        def complete(self, system, prompt, model_cls, max_tokens=8000):
            self.calls += 1
            return model_cls(texts=["eins"])

    backend = Short()
    with pytest.raises(translate.TranslateError):
        translate.translate_resume(backend, RESUME, "de")
    assert backend.calls == 2


# -- the file -----------------------------------------------------------------

def test_tailoring_in_german_makes_the_missing_master(config):
    write_english(config)
    with pytest.raises(ConfigError):
        config.resume_for("de")
    backend = Translator()
    path = translate.ensure_master(config, "de", backend)
    assert Path(path).name == "resume.de.json"
    master = load_resume(path)  # loads like any master
    assert master.basics["label"] == "Backend-Entwicklerin"
    assert config.resume_for("de") == path
    # Made once, then reused.
    translate.ensure_master(config, "de", backend)
    assert backend.calls == 1
    assert translate.status(config, "de") == {
        "language": "de", "path": path, "file": "resume.de.json", "exists": True,
        "translated": True, "stale": False}


def test_a_changed_english_master_is_translated_again(config):
    write_english(config)
    backend = Translator()
    translate.ensure_master(config, "de", backend)
    # A website is not translated text: no new translation for that.
    onboarding.save_website(config, "https://ada.example")
    assert not translate.status(config, "de")["stale"]
    changed = json.loads(json.dumps(RESUME))
    changed["basics"]["label"] = "Senior Backend Engineer"
    write_english(config, changed)
    assert translate.status(config, "de")["stale"]
    translate.ensure_master(config, "de", backend)
    assert backend.calls == 2
    assert json.loads(Path(config.resume_for("de")).read_text())["basics"]["label"] \
        == "Senior Backend-Entwicklerin"


def test_a_german_master_written_by_hand_is_never_replaced(config):
    write_english(config)
    mine = Path(config.resume_path).with_name("resume.de.json")
    mine.write_text(json.dumps({**RESUME, "basics": {"name": "Ada", "label": "Meins"}}),
                    encoding="utf-8")
    backend = Translator()
    assert translate.ensure_master(config, "de", backend) == str(mine)
    assert backend.calls == 0
    assert json.loads(mine.read_text())["basics"]["label"] == "Meins"


def test_without_a_model_a_missing_master_still_says_so(config):
    write_english(config)
    with pytest.raises(ConfigError, match="No de master"):
        translate.ensure_master(config, "de", None)
    assert translate.ensure_master(config, "en", None) == config.resume_path


# -- the web side ---------------------------------------------------------------

@pytest.fixture
def client(config):
    app = web.create_app(config, token="t")
    app.config["TESTING"] = True
    return app.test_client()


def test_profile_offers_the_german_resume_and_makes_it(client, config, monkeypatch):
    onboarding.save_resume(config, RESUME)
    page = client.get("/profile").get_data(as_text=True)
    assert "Create German resume from English" in page

    monkeypatch.setattr(onboarding, "backend_for", lambda cfg, bid: (Translator(), "fake"))
    made = client.post("/api/profile/translate", json={"language": "de"})
    assert made.status_code == 200, made.get_json()
    assert made.get_json()["made"] and made.get_json()["file"] == "resume.de.json"
    assert "translated from your English resume" in client.get("/profile").get_data(as_text=True)

    # What onboarding sends after a save: nothing to do while it is current.
    again = client.post("/api/profile/translate",
                        json={"language": "de", "only_if_needed": True})
    assert again.get_json()["made"] is False


def seed(config, **kw):
    conn = db.connect(config.db_path)
    job = Job(source="x", source_id="1", company="Acme", title="Engineer",
              url="https://example.com", **kw)
    db.upsert_job(conn, job)
    db.set_status(conn, job.fingerprint(), STATUS_APPROVED)
    conn.commit()
    conn.close()
    return job.fingerprint()


def test_edit_opens_the_letter_tailored_for_the_job(client, config):
    onboarding.save_resume(config, RESUME)
    fp = seed(config)
    # No German master: saving a German letter still works (letterhead only).
    saved = client.post(f"/api/cover/{fp}/save", json={
        "text": "Sehr geehrte Damen und Herren,\n\nder Brief.\n\nAda", "language": "de"})
    assert saved.status_code == 200, saved.get_json()

    page = client.get(f"/cover/{fp}").get_data(as_text=True)
    assert "der Brief." in page
    assert "This is the cover letter tailored for this job" in page
    assert '<option value="de" selected>Deutsch (tailored)' in page

    # Asking for the other language says where the tailored one is.
    page = client.get(f"/cover/{fp}?language=en").get_data(as_text=True)
    assert "der Brief." not in page and 'href="?language=de"' in page


def test_edit_finds_the_letter_when_the_database_lost_the_folder(client, config):
    onboarding.save_resume(config, RESUME)
    fp = seed(config)
    conn = db.connect(config.db_path)
    row = db.get(conn, fp)
    conn.close()
    directory = tailor.output_dir(config.output_dir, row)
    work = folder.work_dir(directory)
    work.mkdir(parents=True)
    (work / "cover-letter.md").write_text("Dear team,\n\nThe old one.\n", encoding="utf-8")
    page = client.get(f"/cover/{fp}").get_data(as_text=True)
    assert "The old one." in page


def test_no_letter_yet_says_so(client, config):
    onboarding.save_resume(config, RESUME)
    fp = seed(config)
    page = client.get(f"/cover/{fp}").get_data(as_text=True)
    assert "No cover letter has been made for this job yet" in page
