"""Full Adzuna descriptions, and jobs added by hand."""

from __future__ import annotations

import io

import pytest

from jobpipe import cli, db, enrich
from jobpipe.config import Config
from jobpipe.models import (
    STATUS_APPLIED, STATUS_APPROVED, STATUS_REJECTED, Job, is_unsolicited, manual_job,
    unsolicited_job,
)
from jobpipe.sources import adzuna

CUT = "x" * 497 + "…"


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "jobs.db")


def adzuna_job(description=CUT, source_id="5886393775", title="Engineer"):
    return Job(
        source="adzuna", source_id=source_id, company="Legrand", title=title,
        url=f"https://www.adzuna.de/land/ad/{source_id}?se=abc&v=DEF",
        description=description,
    )


# -- adzuna helpers ------------------------------------------------------


def test_a_description_the_api_cut_is_recognised():
    assert adzuna.is_truncated(CUT)
    assert adzuna.is_truncated("short text ...")


def test_a_full_description_is_not_mistaken_for_a_cut_one():
    assert not adzuna.is_truncated("y" * 3000 + "…")
    assert not adzuna.is_truncated("A complete posting.")
    assert not adzuna.is_truncated(None)


def test_the_details_page_is_derived_from_either_url_shape():
    assert (adzuna.detail_url("https://www.adzuna.de/land/ad/123?se=x", "123")
            == "https://www.adzuna.de/details/123")
    assert (adzuna.detail_url("https://www.adzuna.co.uk/details/9?utm=api", "9")
            == "https://www.adzuna.co.uk/details/9")


def test_no_details_page_for_something_that_is_not_adzuna():
    assert adzuna.detail_url("https://example.com/job/1", "1") is None
    assert adzuna.detail_url("https://www.adzuna.de/details/1", "abc") is None


def test_adzunas_own_heading_is_dropped_and_blank_runs_collapsed():
    raw = "Description\n\nAt a Glance\n\n\n\nWe build things.\n  \n"
    assert adzuna.clean_body(raw) == "At a Glance\n\nWe build things."


class FakePage:
    def __init__(self, status=200, body="Description\nThe whole posting."):
        self.status, self.body = status, body

    def goto(self, url, **kw):
        return type("R", (), {"status": self.status})()

    def locator(self, selector):
        page = self

        class L:
            first = None

            def wait_for(self, **kw):
                if page.body is None:
                    raise TimeoutError("not there")

            def inner_text(self):
                return page.body

        loc = L()
        L.first = loc
        return loc


def test_the_description_is_read_off_the_listing():
    assert adzuna.read_description(FakePage(), "u") == "The whole posting."


def test_a_blocked_listing_says_why():
    with pytest.raises(adzuna.SourceError, match="bot check"):
        adzuna.read_description(FakePage(status=403), "u")


def test_an_expired_listing_is_an_error_not_an_empty_description():
    with pytest.raises(adzuna.SourceError):
        adzuna.read_description(FakePage(body=None), "u")


# -- which jobs get fetched ----------------------------------------------


def test_only_live_cut_off_adzuna_jobs_are_candidates(conn):
    cut = adzuna_job()
    full = adzuna_job(description="complete", source_id="2", title="Other")
    gone = adzuna_job(source_id="3", title="Rejected one")
    other = Job(source="greenhouse", source_id="4", company="A", title="B",
                url="u", description=CUT)
    for job in (cut, full, gone, other):
        db.upsert_job(conn, job)
    db.set_status(conn, gone.fingerprint(), STATUS_REJECTED)

    found = [r["fingerprint"] for r in enrich.candidates(conn)]
    assert found == [cut.fingerprint()]


def test_nothing_to_fetch_opens_no_browser(conn):
    # Would raise ImportError or launch Chromium if it got that far.
    assert enrich.run(conn) == {"fetched": 0, "failed": 0, "total": 0}


def test_tailoring_carries_on_when_the_fetch_cannot_run(conn, monkeypatch, caplog):
    job = adzuna_job()
    db.upsert_job(conn, job)

    def boom(*a, **k):
        raise RuntimeError("no display")

    monkeypatch.setattr(enrich, "run", boom)
    enrich.before_tailoring(Config(), conn, [job.fingerprint()])
    assert "no display" in caplog.text
    assert db.get(conn, job.fingerprint())["description"] == CUT


def test_the_fetch_before_tailoring_can_be_switched_off(conn, monkeypatch):
    job = adzuna_job()
    db.upsert_job(conn, job)
    monkeypatch.setattr(enrich, "run", lambda *a, **k: pytest.fail("should not run"))
    cfg = Config(sources={"adzuna": {"full_descriptions": False}})
    enrich.before_tailoring(cfg, conn, [job.fingerprint()])


# -- adding a job by hand ------------------------------------------------


def test_a_pasted_job_is_approved_and_ready_to_tailor(conn):
    job = manual_job("Radar Engineer", "Build radars.", "Acme")
    assert db.add_manual(conn, job) == "inserted"
    row = db.get(conn, job.fingerprint())
    assert row["status"] == STATUS_APPROVED
    assert row["source"] == "manual"
    assert row["description"] == "Build radars."
    assert [r["fingerprint"] for r in db.untailored_approved(conn)] == [job.fingerprint()]


def test_a_pasted_job_without_a_company_still_has_one(conn):
    assert manual_job("Engineer", "text").company == "unknown"


def test_pasting_over_a_cut_off_job_replaces_its_text(conn):
    fetched = adzuna_job()
    db.upsert_job(conn, fetched)
    db.set_status(conn, fetched.fingerprint(), STATUS_REJECTED)

    pasted = manual_job("Engineer", "The full posting.", "Legrand")
    assert pasted.fingerprint() == fetched.fingerprint()
    assert db.add_manual(conn, pasted) == "updated"

    row = db.get(conn, fetched.fingerprint())
    assert row["description"] == "The full posting."
    assert row["status"] == STATUS_APPROVED
    assert row["url"].startswith("https://www.adzuna.de/")  # blank url kept the old


def test_pasting_does_not_unapply_a_job(conn):
    job = manual_job("Engineer", "v1", "Acme")
    db.add_manual(conn, job)
    db.set_status(conn, job.fingerprint(), STATUS_APPLIED)
    db.add_manual(conn, manual_job("Engineer", "v2", "Acme"))
    assert db.get(conn, job.fingerprint())["status"] == STATUS_APPLIED


def test_jobpipe_add_reads_the_description_from_stdin(tmp_path, monkeypatch, capsys):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(f"db_path: {tmp_path / 'jobs.db'}\n", encoding="utf-8")
    monkeypatch.setattr("sys.stdin", io.StringIO("Line one.\nLine two.\n"))

    rc = cli.main(["-c", str(cfg_path), "add", "--title", "Tester",
                   "--company", "Acme"])
    assert rc == 0
    assert "jobpipe tailor" in capsys.readouterr().out

    conn = db.connect(tmp_path / "jobs.db")
    (row,) = db.by_status(conn, STATUS_APPROVED)
    assert row["title"] == "Tester"
    assert row["description"] == "Line one.\nLine two."


def test_an_unsolicited_application_carries_the_company_profile(conn):
    job = unsolicited_job(
        "Embedded Engineer", "Acme GmbH",
        company_info="Acme builds radar sensors for trains.",
        description="Firmware for their sensor line.",
        contact="Jana Weber",
    )
    assert db.add_manual(conn, job) == "inserted"
    row = db.get(conn, job.fingerprint())
    assert is_unsolicited(row)
    assert row["status"] == STATUS_APPROVED
    text = row["description"]
    assert "Unsolicited application" in text
    assert "Contact person: Jana Weber" in text
    assert "Acme builds radar sensors" in text
    assert "Firmware for their sensor line." in text
    # Profile first, then the role: the order the prompt reads them in.
    assert text.index("About the company") < text.index("The role I am aiming for")


def test_an_unsolicited_application_needs_no_role_text(conn):
    job = unsolicited_job("Engineer", "Acme", company_info="Makes radars.")
    assert "The role I am aiming for" not in job.description
    assert "Makes radars." in job.description


def test_re_adding_by_hand_switches_between_the_two_kinds(conn):
    db.add_manual(conn, manual_job("Engineer", "A posting.", "Acme"))
    db.add_manual(conn, unsolicited_job("Engineer", "Acme", company_info="Radars."))
    assert db.get(conn, manual_job("Engineer", "x", "Acme").fingerprint())["source"] == "unsolicited"


def test_a_board_job_is_not_relabelled_unsolicited(conn):
    fetched = adzuna_job()
    db.upsert_job(conn, fetched)
    db.add_manual(conn, unsolicited_job("Engineer", "Legrand", company_info="x"))
    assert db.get(conn, fetched.fingerprint())["source"] == "adzuna"


def test_is_unsolicited_tolerates_rows_without_a_source():
    assert not is_unsolicited({"title": "x"})
    assert not is_unsolicited({"source": None})


def test_jobpipe_add_unsolicited_reads_the_company_profile(tmp_path, capsys):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(f"db_path: {tmp_path / 'jobs.db'}\n", encoding="utf-8")
    info = tmp_path / "acme.md"
    info.write_text("Acme builds radar sensors.", encoding="utf-8")

    rc = cli.main(["-c", str(cfg_path), "add", "--unsolicited", "--title", "Engineer",
                   "--company", "Acme", "--company-info-file", str(info),
                   "--contact", "Jana Weber"])
    assert rc == 0
    conn = db.connect(tmp_path / "jobs.db")
    (row,) = db.by_status(conn, STATUS_APPROVED)
    assert is_unsolicited(row)
    assert "Acme builds radar sensors." in row["description"]


def test_jobpipe_add_unsolicited_needs_a_company(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(f"db_path: {tmp_path / 'jobs.db'}\n", encoding="utf-8")
    info = tmp_path / "acme.md"
    info.write_text("Profile.", encoding="utf-8")
    assert cli.main(["-c", str(cfg_path), "add", "--unsolicited", "--title", "Engineer",
                     "--company-info-file", str(info)]) == 2


def test_jobpipe_add_refuses_an_empty_description(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(f"db_path: {tmp_path / 'jobs.db'}\n", encoding="utf-8")
    monkeypatch.setattr("sys.stdin", io.StringIO("   \n"))
    assert cli.main(["-c", str(cfg_path), "add", "--title", "Tester"]) == 2
