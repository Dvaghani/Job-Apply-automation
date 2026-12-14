"""Replace cut-off Adzuna descriptions with the full text.

Adzuna's search API returns only the first ~500 characters of a posting.
That is enough to score roughly and nowhere near enough to tailor from:
the requirements list is usually the part that got cut. The full text is on
the listing page, which only a visible browser can read (see
`sources.adzuna`), so this opens one window, walks the listings in it, and
writes each description back to the database.

A window appearing is the cost of getting past the bot check. It only
reads: it navigates to listing URLs and nothing is clicked or typed.
"""

from __future__ import annotations

import logging
import time

from . import db
from .models import STATUS_APPROVED, STATUS_NEW, STATUS_SCORED
from .sources import adzuna
from .sources.base import SourceError

log = logging.getLogger(__name__)

# Jobs still in play. Rejected and applied ones have no use for a better text.
LIVE = (STATUS_NEW, STATUS_SCORED, STATUS_APPROVED)

# A pause between listings, so a batch reads like a person paging through
# rather than a scraper — and gets through the bot check like one.
PAUSE_SECONDS = 1.0


def needs_full_text(row) -> bool:
    return row["source"] == "adzuna" and adzuna.is_truncated(row["description"])


def candidates(conn, fingerprints: list[str] | None = None) -> list:
    """The jobs to fetch: the given ones, or every live truncated Adzuna job."""
    if fingerprints:
        rows = [db.get(conn, fp) for fp in fingerprints]
        return [r for r in rows if r is not None and needs_full_text(r)]
    return [r for r in db.with_source(conn, "adzuna", LIVE) if needs_full_text(r)]


def run(
    conn,
    fingerprints: list[str] | None = None,
    limit: int | None = None,
    headless: bool = False,
) -> dict:
    """Fetch full descriptions. Returns counts of fetched/failed/total.

    Each description is committed as soon as it is read, so stopping a long
    run halfway keeps everything it already got.
    """
    rows = candidates(conn, fingerprints)
    if limit:
        rows = rows[:limit]
    result = {"fetched": 0, "failed": 0, "total": len(rows)}
    if not rows:
        return result

    from playwright.sync_api import sync_playwright

    from .autofill import launch_chromium

    log.info("fetching the full description of %d Adzuna job(s)", len(rows))
    with sync_playwright() as p:
        browser = launch_chromium(p, headless=headless)
        try:
            page = browser.new_page()
            for i, row in enumerate(rows):
                if i:
                    time.sleep(PAUSE_SECONDS)
                label = f"{row['title']} @ {row['company']}"
                url = adzuna.detail_url(row["url"], row["source_id"])
                if url is None:
                    log.warning("  %s: no Adzuna listing URL to read", label)
                    result["failed"] += 1
                    continue
                try:
                    text = adzuna.read_description(page, url)
                except SourceError as exc:
                    log.warning("  %s: %s", label, exc)
                    result["failed"] += 1
                    continue
                db.set_description(conn, row["fingerprint"], text)
                conn.commit()
                result["fetched"] += 1
                log.info(
                    "  %s: %d -> %d characters",
                    label, len(row["description"] or ""), len(text),
                )
        finally:
            browser.close()
    return result


def before_tailoring(config, conn, fingerprints: list[str]) -> None:
    """Best-effort fetch for the jobs about to be tailored.

    Never fatal: no Playwright, no display, or a blocked page leaves the
    short description in place and tailoring goes ahead with a warning —
    the same outcome as before this existed, just said out loud.
    """
    if not (config.adzuna or {}).get("full_descriptions", True):
        return
    if not candidates(conn, fingerprints):
        return
    try:
        result = run(conn, fingerprints)
    except ImportError:
        log.warning(
            "Adzuna descriptions are cut at ~500 characters and Playwright is "
            "not installed to fetch the rest — pip install playwright, or paste "
            "the description with `jobpipe add`."
        )
        return
    except Exception as exc:  # no display, browser missing, crash
        log.warning(
            "could not fetch full Adzuna descriptions (%s) — tailoring from the "
            "short text. Paste it with `jobpipe add` instead.", str(exc)[:100],
        )
        return
    if result["failed"]:
        log.warning(
            "%d Adzuna description(s) are still cut short — tailoring from the "
            "short text for those.", result["failed"],
        )
