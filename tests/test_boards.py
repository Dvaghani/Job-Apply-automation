"""Which job board a scraped posting was found on."""

from __future__ import annotations

from jobpipe import db
from jobpipe.models import Job, board_from_url, board_name, found_on
from jobpipe.sources import mcp as source


def row(**fields):
    base = {"title": "AI Engineer", "official_url": "https://acme.example/jobs/1"}
    return source._job({**base, **fields}, None)


def test_the_scrapers_platform_names_the_board():
    assert row(company_name="Acme", platform="StepStone").board == "StepStone"
    assert row(company_name="Acme", platform="xing").board == "XING"


def test_without_a_platform_the_links_tell():
    job = row(company_name="Acme", platform_url="https://de.indeed.com/viewjob?jk=1")
    assert job.board == "Indeed"
    assert job.url == "https://acme.example/jobs/1"  # still the employer's own page
    assert row(company_name="Acme").board == ""


def test_an_advertiser_stands_in_for_a_missing_company():
    assert row(advertiser_name="Acme GmbH").company == "Acme GmbH"
    assert row(company_name="Acme", advertiser_name="Agency").company == "Acme"


def test_board_names_and_addresses():
    assert board_name("LinkedIn") == "LinkedIn"
    assert board_name("Some Board") == "Some Board"
    assert board_from_url("https://www.stepstone.de/stellenangebote--x") == "StepStone"
    assert board_from_url("https://join.com/companies/acme/1") == "JOIN"
    assert board_from_url("https://acme.de/karriere") == ""


def test_the_board_is_stored_and_filled_in_for_older_rows(tmp_path):
    conn = db.connect(tmp_path / "jobs.db")
    job = Job(source="mcp", source_id="1", company="Acme", title="Eng",
              url="https://acme.example/1")
    db.upsert_job(conn, job)
    assert found_on(db.get(conn, job.fingerprint())) == "MCP scraper"
    job.board = "StepStone"
    db.upsert_job(conn, job)  # seen again, now with its board
    assert found_on(db.get(conn, job.fingerprint())) == "StepStone"
    job.board = "Indeed"
    db.upsert_job(conn, job)  # a board once known stays
    assert db.get(conn, job.fingerprint())["board"] == "StepStone"


def test_an_old_scraped_row_is_named_by_its_link(tmp_path):
    conn = db.connect(tmp_path / "jobs.db")
    job = Job(source="mcp", source_id="1", company="Acme", title="Eng",
              url="https://www.stepstone.de/stellenangebote--1")
    db.upsert_job(conn, job)
    assert found_on(db.get(conn, job.fingerprint())) == "StepStone"
    other = Job(source="greenhouse", source_id="2", company="Acme", title="Ops",
                url="https://boards.greenhouse.io/acme/2")
    db.upsert_job(conn, other)
    assert found_on(db.get(conn, other.fingerprint())) == "greenhouse"
