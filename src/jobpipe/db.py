"""SQLite storage. One file, no server, easy to back up and inspect."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .models import (
    ALL_STATUSES,
    STATUS_APPLIED,
    STATUS_APPROVED,
    STATUS_NEW,
    STATUS_REJECTED,
    STATUS_SCORED,
    Job,
    utcnow,
)

TABLE_DDL = """
CREATE TABLE IF NOT EXISTS jobs (
    fingerprint   TEXT PRIMARY KEY,
    source        TEXT NOT NULL,
    source_id     TEXT NOT NULL,
    company       TEXT NOT NULL,
    title         TEXT NOT NULL,
    url           TEXT NOT NULL,
    location      TEXT,
    description   TEXT,
    remote        INTEGER DEFAULT 0,
    salary_min    INTEGER,
    salary_max    INTEGER,
    posted_at     TEXT,
    status        TEXT NOT NULL DEFAULT 'new',
    score         INTEGER,
    score_reason  TEXT,
    score_flags   TEXT,
    filter_reason TEXT,
    first_seen    TEXT NOT NULL,
    last_seen     TEXT NOT NULL,
    decided_at    TEXT,
    applied_at    TEXT,
    notes         TEXT,
    tailored_at   TEXT,
    output_dir    TEXT,
    extra_skills  TEXT,
    skill_suggestions TEXT,
    board         TEXT,
    apply_state   TEXT,
    apply_note    TEXT,
    apply_answers TEXT,
    apply_tried_at TEXT
);
"""

INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_score  ON jobs(score DESC);
"""

# Every nullable column, so a database written by an older version can be
# brought forward. CREATE TABLE only fires on a fresh file, so this is the
# only thing standing between an existing jobs.db and a crash on upgrade.
OPTIONAL_COLUMNS = {
    "location": "TEXT",
    "description": "TEXT",
    "remote": "INTEGER DEFAULT 0",
    "salary_min": "INTEGER",
    "salary_max": "INTEGER",
    "posted_at": "TEXT",
    "score": "INTEGER",
    "score_reason": "TEXT",
    "score_flags": "TEXT",
    "filter_reason": "TEXT",
    "decided_at": "TEXT",
    "applied_at": "TEXT",
    "notes": "TEXT",
    "tailored_at": "TEXT",
    "output_dir": "TEXT",
    "extra_skills": "TEXT",
    "skill_suggestions": "TEXT",
    "board": "TEXT",
    "apply_state": "TEXT",
    "apply_note": "TEXT",
    "apply_answers": "TEXT",
    "apply_tried_at": "TEXT",
}


def _migrate(conn: sqlite3.Connection) -> None:
    """Add any column this version expects and the file doesn't have.

    Must run before the indexes: an index over a column the old table
    lacks fails outright.
    """
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
    for column, decl in OPTIONAL_COLUMNS.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {column} {decl}")


def connect(db_path: str | Path, *, init: bool = True) -> sqlite3.Connection:
    # Waits up to 30 s for another process's write (Tailor and Apply can run
    # side by side) instead of failing at once with "database is locked".
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    if init:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(TABLE_DDL)
        _migrate(conn)
        conn.executescript(INDEX_DDL)
        conn.commit()
    return conn


def upsert_job(conn: sqlite3.Connection, job: Job) -> str:
    """Insert a job, or refresh `last_seen` if we already have it.

    Returns "inserted" or "seen". An existing row is never overwritten —
    re-ingesting must not resurrect something I already rejected, or wipe
    a score I already paid for.
    """
    fp = job.fingerprint()
    now = utcnow()
    cur = conn.execute("SELECT fingerprint FROM jobs WHERE fingerprint = ?", (fp,))
    if cur.fetchone() is not None:
        # Only fills a board an older version never recorded; nothing else.
        conn.execute(
            "UPDATE jobs SET last_seen = ?, board = COALESCE(NULLIF(board, ''), NULLIF(?, ''))"
            " WHERE fingerprint = ?", (now, job.board, fp))
        return "seen"

    conn.execute(
        """
        INSERT INTO jobs (
            fingerprint, source, source_id, company, title, url, location,
            description, remote, salary_min, salary_max, posted_at,
            status, first_seen, last_seen, board
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            fp, job.source, job.source_id, job.company, job.title, job.url,
            job.location, job.description, int(job.is_remote()),
            job.salary_min, job.salary_max, job.posted_at,
            STATUS_NEW, now, now, job.board or None,
        ),
    )
    return "inserted"


def set_description(conn: sqlite3.Connection, fingerprint: str, description: str) -> None:
    """Replace a job's description — with the full text, once it is known."""
    conn.execute(
        "UPDATE jobs SET description = ? WHERE fingerprint = ?",
        (description, fingerprint),
    )


def save_extra_skills(conn: sqlite3.Connection, fingerprint: str, skills: list[str]) -> None:
    """The skills you confirmed for this job's resume. An empty list clears them."""
    conn.execute(
        "UPDATE jobs SET extra_skills = ? WHERE fingerprint = ?",
        (json.dumps(skills, ensure_ascii=False) if skills else None, fingerprint),
    )


def add_manual(conn: sqlite3.Connection, job: Job) -> str:
    """Store a job you pasted in yourself, approved and ready to tailor.

    Returns "inserted" or "updated". Unlike `upsert_job`, an existing row
    *is* changed: the same role already fetched from a board (often with a
    cut-off description) gets the pasted text, because you pasting it is a
    more deliberate act than any source run. Its status becomes approved —
    adding a job by hand is saying yes to it — unless it was already applied
    to, which is not something to walk back.
    """
    fp = job.fingerprint()
    existing = get(conn, fp)
    if existing is None:
        now = utcnow()
        conn.execute(
            """
            INSERT INTO jobs (
                fingerprint, source, source_id, company, title, url, location,
                description, remote, status, first_seen, last_seen, decided_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                fp, job.source, job.source_id, job.company, job.title, job.url,
                job.location, job.description, int(job.is_remote()),
                STATUS_APPROVED, now, now, now,
            ),
        )
        return "inserted"

    conn.execute(
        """
        UPDATE jobs
        SET description = ?,
            url = CASE WHEN ? != '' THEN ? ELSE url END,
            location = CASE WHEN ? != '' THEN ? ELSE location END,
            -- Re-added by hand as the other kind: follow it. A job a board
            -- listed stays that board's — it was advertised after all.
            source = CASE WHEN source IN ('manual', 'unsolicited') THEN ?
                          ELSE source END
        WHERE fingerprint = ?
        """,
        (job.description, job.url, job.url, job.location, job.location,
         job.source, fp),
    )
    if existing["status"] != STATUS_APPLIED:
        set_status(conn, fp, STATUS_APPROVED)
    return "updated"


def reject_by_filter(conn: sqlite3.Connection, fingerprint: str, reason: str) -> None:
    conn.execute(
        "UPDATE jobs SET status = ?, filter_reason = ?, decided_at = ? WHERE fingerprint = ?",
        (STATUS_REJECTED, reason, utcnow(), fingerprint),
    )


def save_score(
    conn: sqlite3.Connection,
    fingerprint: str,
    score: int,
    reason: str,
    flags: list[str] | None = None,
    set_status: bool = True,
) -> None:
    """Record a fit score.

    `set_status=False` scores a job without moving it: rescoring one you have
    already approved must not drop it back into the review queue and lose the
    decision you made.
    """
    if set_status:
        conn.execute(
            """
            UPDATE jobs SET score = ?, score_reason = ?, score_flags = ?, status = ?
            WHERE fingerprint = ?
            """,
            (score, reason, json.dumps(flags or []), STATUS_SCORED, fingerprint),
        )
        return
    conn.execute(
        "UPDATE jobs SET score = ?, score_reason = ?, score_flags = ? WHERE fingerprint = ?",
        (score, reason, json.dumps(flags or []), fingerprint),
    )


def set_status(conn: sqlite3.Connection, fingerprint: str, status: str) -> None:
    if status not in ALL_STATUSES:
        raise ValueError(f"Unknown status: {status}")
    applied_at = utcnow() if status == STATUS_APPLIED else None
    conn.execute(
        """
        UPDATE jobs
        SET status = ?,
            decided_at = ?,
            applied_at = COALESCE(?, applied_at)
        WHERE fingerprint = ?
        """,
        (status, utcnow(), applied_at, fingerprint),
    )


# -- applying ----------------------------------------------------------------

def apply_queue(conn: sqlite3.Connection, fingerprints: list[str] | None = None) -> list:
    """Approved jobs to apply to, oldest decision first.

    Named jobs are taken as they are, a stopped one included: naming it is
    asking to try again. Without names, only jobs never tried, or ready.
    """
    if fingerprints:
        marks = ",".join("?" * len(fingerprints))
        return conn.execute(
            f"SELECT * FROM jobs WHERE status = ? AND fingerprint IN ({marks})",
            (STATUS_APPROVED, *fingerprints)).fetchall()
    return conn.execute(
        "SELECT * FROM jobs WHERE status = ? AND (apply_state IS NULL OR apply_state = 'ready')"
        " ORDER BY decided_at", (STATUS_APPROVED,)).fetchall()


def sent_today(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE apply_state = 'sent' AND date(applied_at) = date('now')"
    ).fetchone()[0]


def sent_ever(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM jobs WHERE apply_state = 'sent'").fetchone()[0]


def apply_answers(row) -> dict:
    """The answers you gave for one job's form, question -> text."""
    try:
        saved = json.loads(row["apply_answers"] or "{}")
    except (TypeError, ValueError):
        return {}
    return {q: a["answer"] for q, a in saved.items()
            if isinstance(a, dict) and a.get("by") == "you" and a.get("answer")}


def save_apply(conn: sqlite3.Connection, fingerprint: str, state: str, note: str,
               answers: dict) -> None:
    """Record how applying went; a sent job is marked applied."""
    conn.execute(
        "UPDATE jobs SET apply_state = ?, apply_note = ?, apply_answers = ?, apply_tried_at = ?"
        " WHERE fingerprint = ?",
        (state, note, json.dumps(answers, ensure_ascii=False), utcnow(), fingerprint))
    if state == "sent":
        set_status(conn, fingerprint, STATUS_APPLIED)


def give_answers(conn: sqlite3.Connection, fingerprint: str, given: dict) -> None:
    """Your answers for a job's questions; they win on the next try."""
    row = get(conn, fingerprint)
    try:
        saved = json.loads(row["apply_answers"] or "{}") if row else {}
    except ValueError:
        saved = {}
    for question, answer in given.items():
        saved[question] = {"answer": answer, "by": "you"}
    conn.execute("UPDATE jobs SET apply_answers = ? WHERE fingerprint = ?",
                 (json.dumps(saved, ensure_ascii=False), fingerprint))


def clear_tailored(conn: sqlite3.Connection, fingerprint: str) -> None:
    """Forget a job's tailored output, returning it to the tailoring queue.

    The job keeps its status and its score: only the documents are gone.
    """
    conn.execute(
        "UPDATE jobs SET tailored_at = NULL, output_dir = NULL WHERE fingerprint = ?",
        (fingerprint,),
    )


def mark_tailored(conn: sqlite3.Connection, fingerprint: str, directory: str) -> None:
    """Record where a job's tailored documents were written.

    Stored with forward slashes whatever the platform. A Windows path in the
    database is one filename with a backslash in it on Linux, not a folder —
    which silently turns every tailored job back into an untailored one the
    moment the database moves between machines.
    """
    conn.execute(
        "UPDATE jobs SET tailored_at = ?, output_dir = ? WHERE fingerprint = ?",
        (utcnow(), Path(directory).as_posix(), fingerprint),
    )


def tailored(
    conn: sqlite3.Connection, status: str | None = None
) -> list[sqlite3.Row]:
    """Jobs with tailored output on disk, newest first.

    `status` narrows to one status — the usual caller wants the approved
    ones, not everything ever tailored.
    """
    sql = """
        SELECT * FROM jobs
        WHERE tailored_at IS NOT NULL AND output_dir IS NOT NULL
    """
    params: tuple = ()
    if status is not None:
        sql += " AND status = ?"
        params = (status,)
    return list(conn.execute(sql + " ORDER BY tailored_at DESC", params))


def untailored_approved(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Approved jobs with no tailored output yet — the tailoring work queue."""
    return list(
        conn.execute(
            """
            SELECT * FROM jobs
            WHERE status = ? AND tailored_at IS NULL
            ORDER BY score DESC
            """,
            (STATUS_APPROVED,),
        )
    )


def unscored(conn: sqlite3.Connection, limit: int | None = None) -> list[sqlite3.Row]:
    sql = "SELECT * FROM jobs WHERE status = ? ORDER BY first_seen DESC"
    params: tuple = (STATUS_NEW,)
    if limit:
        sql += " LIMIT ?"
        params += (limit,)
    return list(conn.execute(sql, params))


def review_queue(conn: sqlite3.Connection, min_score: int = 0) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            """
            SELECT * FROM jobs
            WHERE status = ? AND COALESCE(score, 0) >= ?
            ORDER BY score DESC, first_seen DESC
            """,
            (STATUS_SCORED, min_score),
        )
    )


def rescorable(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Everything still live in the pipeline, for scoring again.

    Scored and approved jobs — the ones that survived the hard filters and
    have not been decided against. Their scores are a function of your
    profile, so editing the profile makes every one of them stale. Rejected
    jobs are left alone: a filter rejection was never an LLM judgement, and
    a rejection you made yourself is not for this to revisit.
    """
    return list(
        conn.execute(
            """
            SELECT * FROM jobs
            WHERE status IN (?, ?)
            ORDER BY COALESCE(score, 0) DESC, first_seen DESC
            """,
            (STATUS_SCORED, STATUS_APPROVED),
        )
    )


def below_threshold(conn: sqlite3.Connection, min_score: int = 0) -> list[sqlite3.Row]:
    """Scored jobs the review queue hides because they missed `min_score`.

    They are not rejected — nobody looked at them. Without a way to list
    them they are invisible everywhere, which makes a threshold set slightly
    too high indistinguishable from a pipeline that found nothing.
    """
    return list(
        conn.execute(
            """
            SELECT * FROM jobs
            WHERE status = ? AND COALESCE(score, 0) < ?
            ORDER BY score DESC, first_seen DESC
            """,
            (STATUS_SCORED, min_score),
        )
    )


def with_source(
    conn: sqlite3.Connection, source: str, statuses: tuple[str, ...]
) -> list[sqlite3.Row]:
    """Jobs from one source in the given statuses, best first."""
    marks = ",".join("?" * len(statuses))
    return list(
        conn.execute(
            f"""
            SELECT * FROM jobs
            WHERE source = ? AND status IN ({marks})
            ORDER BY COALESCE(score, 0) DESC, first_seen DESC
            """,
            (source, *statuses),
        )
    )


def by_status(conn: sqlite3.Connection, status: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM jobs WHERE status = ? ORDER BY decided_at DESC", (status,)
        )
    )


def get(conn: sqlite3.Connection, fingerprint: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM jobs WHERE fingerprint = ?", (fingerprint,)
    ).fetchone()


def stats(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")
    counts = {r["status"]: r["n"] for r in rows}
    return {s: counts.get(s, 0) for s in ALL_STATUSES}
