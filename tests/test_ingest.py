from jobpipe import db, ingest
from jobpipe.config import Config, Filters
from jobpipe.models import Job


def make(**kw):
    base = dict(source="greenhouse", source_id="1", company="Acme", title="Senior Engineer", url="u")
    base.update(kw)
    return Job(**base)


def run_with(monkeypatch, tmp_path, jobs, filters=None):
    config = Config(filters=filters or Filters(), db_path=str(tmp_path / "t.db"))
    monkeypatch.setattr(ingest, "collect", lambda cfg, rep: jobs)
    conn = db.connect(config.db_path)
    return config, conn, ingest.run(config, conn)


def test_counts_new_and_duplicate(monkeypatch, tmp_path):
    jobs = [make(source_id="1"), make(source_id="2", title="Data Engineer")]
    config, conn, report = run_with(monkeypatch, tmp_path, jobs)
    assert (report.fetched, report.inserted, report.duplicates) == (2, 2, 0)

    # A second run over the same postings must add nothing.
    again = ingest.run(config, conn)
    assert (again.inserted, again.duplicates) == (0, 2)


def test_same_role_from_two_sources_collapses(monkeypatch, tmp_path):
    jobs = [
        make(source="greenhouse", source_id="1", title="Senior Engineer (Remote)"),
        make(source="lever", source_id="2", title="Senior Engineer"),
    ]
    _, _, report = run_with(monkeypatch, tmp_path, jobs)
    assert report.inserted == 1
    assert report.duplicates == 1


def test_filtered_jobs_are_stored_but_rejected(monkeypatch, tmp_path):
    jobs = [make(title="Engineering Intern"), make(source_id="2", title="Senior Engineer")]
    filters = Filters(title_exclude=["intern"])
    _, conn, report = run_with(monkeypatch, tmp_path, jobs, filters)
    assert report.inserted == 2
    assert report.filtered == 1
    # Filtered rows stay in the DB so re-ingest doesn't re-surface them.
    assert db.stats(conn)["rejected"] == 1
    assert db.stats(conn)["new"] == 1


def test_source_errors_are_collected_not_raised(monkeypatch, tmp_path):
    def boom(cfg, rep):
        rep.errors.append("greenhouse/acme: 404")
        return [make()]

    config = Config(db_path=str(tmp_path / "t.db"))
    monkeypatch.setattr(ingest, "collect", boom)
    report = ingest.run(config, db.connect(config.db_path))
    assert report.errors and report.inserted == 1


def test_empty_adzuna_queries_are_reported_not_silent(monkeypatch, tmp_path):
    """Credentials with no queries fetches nothing and raised nothing — it
    looked identical to 'no new jobs'."""
    config = Config(
        sources={"adzuna": {"app_id": "a", "app_key": "b", "queries": []}},
        db_path=str(tmp_path / "t.db"),
    )
    conn = db.connect(config.db_path)
    report = ingest.run(config, conn)
    assert any("queries" in e for e in report.errors)


def test_no_sources_configured_is_reported(tmp_path):
    config = Config(db_path=str(tmp_path / "t.db"))
    report = ingest.run(config, db.connect(config.db_path))
    assert any("no sources configured" in e for e in report.errors)


def test_lone_surrogates_from_any_source_are_cleaned_and_stored(monkeypatch, tmp_path):
    jobs = [
        make(
            source="adzuna",
            source_id="id-\ud83d",
            company="Acme\ud83d",
            title="Senior \ud83d\ude00 Engineer\udc00",
            url="https://example.com/\ud83d",
            location="Berlin\x00",
            description="Great role \ud83d\x00",
            posted_at="2026-12-01\ud83d",
            raw={"k\ud83d": "v\udc00"},
        ),
        make(source="greenhouse", source_id="2", company="Beta", title="Staff Engineer"),
    ]
    config = Config(sources={"greenhouse": ["acme"]}, db_path=str(tmp_path / "t.db"))
    monkeypatch.setattr(ingest, "collect", lambda cfg, rep: jobs)
    conn = db.connect(config.db_path)
    report = ingest.run(config, conn)
    assert report.errors == []
    assert report.inserted == 2
    stored = db.get(conn, jobs[0].fingerprint())
    assert stored["company"] == "Acme"
    assert stored["title"] == "Senior \U0001f600 Engineer"
    assert stored["description"] == "Great role "
    assert "\x00" not in stored["location"]


def test_one_unstorable_job_is_reported_without_losing_the_others(monkeypatch, tmp_path):
    jobs = [
        make(source_id="1", title="First Engineer"),
        make(source_id="2", title="Broken Engineer", salary_min=10**30),
        make(source_id="3", title="Third Engineer"),
    ]
    config = Config(sources={"greenhouse": ["acme"]}, db_path=str(tmp_path / "t.db"))
    monkeypatch.setattr(ingest, "collect", lambda cfg, rep: jobs)
    conn = db.connect(config.db_path)
    report = ingest.run(config, conn)
    assert report.inserted == 2
    assert len(report.errors) == 1
    assert "greenhouse/2" in report.errors[0]
    assert db.get(conn, jobs[0].fingerprint()) is not None
    assert db.get(conn, jobs[1].fingerprint()) is None
    assert db.get(conn, jobs[2].fingerprint()) is not None


def test_a_source_switched_off_is_not_asked(monkeypatch):
    asked = []
    monkeypatch.setattr(ingest.adzuna, "fetch", lambda **kw: asked.append("adzuna") or [])
    monkeypatch.setattr(ingest.lever, "fetch", lambda site: asked.append("lever") or [])
    sources = {"adzuna": {"app_id": "i", "app_key": "k", "queries": ["x"]}, "lever": ["a"]}
    ingest.collect(Config(sources=sources), ingest.IngestReport())
    assert asked == ["lever", "adzuna"]

    asked.clear()
    report = ingest.IngestReport()
    ingest.collect(Config(sources={**sources, "enabled": {"adzuna": False}}), report)
    assert asked == ["lever"] and report.errors == []


def test_every_scraper_setup_that_is_on_is_asked(monkeypatch):
    asked = []

    def fetch(block, reader, errors):
        asked.append(block["tool"])
        if block["tool"] == "broken":
            errors.append("the actor failed")
        return []

    monkeypatch.setattr(ingest.mcp, "fetch", fetch)
    sources = {
        "mcp": {"enabled": True, "tool": "first"},
        "mcp_2": {"enabled": False, "tool": "off"},
        "mcp_3": {"enabled": True, "tool": "broken", "name": "StepStone"},
        "mcp_x": {"enabled": True, "tool": "not a setup"},
    }
    report = ingest.IngestReport()
    ingest.collect(Config(sources=sources), report)
    assert asked == ["first", "broken"]
    assert report.errors == ["StepStone: the actor failed"]
