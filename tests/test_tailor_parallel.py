"""Tailoring uses "Parallel workers": several model calls at once, each job
saved the moment it is done."""

import json
import threading

import pytest

from jobpipe import db, tailor
from jobpipe.config import Config
from jobpipe.models import STATUS_APPROVED, Job

from test_tailor_integration import HONEST, MASTER, _FakeBackend


def approved_jobs(tmp_path, n, concurrency):
    (tmp_path / "resume.json").write_text(json.dumps(MASTER))
    config = Config(
        db_path=str(tmp_path / "jobs.db"),
        resume_path=str(tmp_path / "resume.json"),
        output_dir=str(tmp_path / "applications"),
        concurrency=concurrency,
    )
    conn = db.connect(config.db_path)
    fps = []
    for i in range(n):
        job = Job(source="greenhouse", source_id=str(i), company=f"Globex {i}",
                  title="Staff Backend Engineer", url=f"https://x/{i}",
                  location="Remote", description="We run Python and Postgres at scale.")
        db.upsert_job(conn, job)
        db.set_status(conn, job.fingerprint(), STATUS_APPROVED)
        fps.append(job.fingerprint())
    conn.commit()
    return config, conn, fps


@pytest.fixture(autouse=True)
def no_pdf(monkeypatch):
    monkeypatch.setattr(tailor, "write_pdf", lambda html, pdf: (None, 0))
    monkeypatch.setattr(tailor, "write_latex_pdf", lambda tex: (None, 0))
    monkeypatch.setattr(tailor.llm, "build", lambda cfg: _FakeBackend())


def test_jobs_are_tailored_side_by_side(tmp_path, monkeypatch):
    config, conn, fps = approved_jobs(tmp_path, 4, concurrency=4)
    # Each call waits for a second one to be running at the same moment; one
    # at a time, the barrier would time out and every job would fail.
    together = threading.Barrier(2, timeout=10)
    lock = threading.Lock()
    now = peak = 0

    def model_call(*a, **k):
        nonlocal now, peak
        with lock:
            now += 1
            peak = max(peak, now)
        try:
            together.wait()
        finally:
            with lock:
                now -= 1
        return HONEST

    monkeypatch.setattr(tailor, "tailor_one", model_call)
    assert tailor.run(config, conn, fps) == {"tailored": 4, "failed": 0, "flagged": 0}
    assert peak >= 2
    assert all(db.get(conn, fp)["tailored_at"] for fp in fps)


def test_each_job_is_saved_as_soon_as_it_is_done(tmp_path, monkeypatch):
    """A second connection, as the dashboard has, sees a job while others still run."""
    config, conn, fps = approved_jobs(tmp_path, 2, concurrency=2)
    first_saved = threading.Event()
    seen = []

    def model_call(backend, resume, row, *a, **k):
        if row["fingerprint"] == fps[1]:
            assert first_saved.wait(10)
            dashboard = db.connect(config.db_path, init=False)
            seen.append(bool(db.get(dashboard, fps[0])["tailored_at"]))
            dashboard.close()
        return HONEST

    real_mark = db.mark_tailored

    def mark(conn_, fp, directory):
        real_mark(conn_, fp, directory)
        if fp == fps[0]:
            conn_.commit()
            first_saved.set()

    monkeypatch.setattr(tailor, "tailor_one", model_call)
    monkeypatch.setattr(db, "mark_tailored", mark)
    assert tailor.run(config, conn, fps)["tailored"] == 2
    assert seen == [True]


def test_one_worker_still_works_and_a_failure_spares_the_rest(tmp_path, monkeypatch):
    config, conn, fps = approved_jobs(tmp_path, 3, concurrency=1)

    def model_call(backend, resume, row, *a, **k):
        if row["fingerprint"] == fps[1]:
            raise tailor.LLMError("rate limited")
        return HONEST

    monkeypatch.setattr(tailor, "tailor_one", model_call)
    assert tailor.run(config, conn, fps) == {"tailored": 2, "failed": 1, "flagged": 0}
    assert db.get(conn, fps[1])["tailored_at"] is None
