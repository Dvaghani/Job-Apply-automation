"""Adzuna aggregator API.

    https://api.adzuna.com/v1/api/jobs/{country}/search/{page}

Free tier is ~1,000 calls/month. Needs an app_id and app_key from
https://developer.adzuna.com/ — put them in config.yaml or set
ADZUNA_APP_ID / ADZUNA_APP_KEY in the environment.

Unlike the ATS sources this is a broad aggregator, so it's noisy. Use it
to catch companies that aren't on your watchlist yet.
"""

from __future__ import annotations

import logging
import os
import re

from ..models import Job, strip_html
from .base import NotFound, SourceError, fetch_json

log = logging.getLogger(__name__)

API = "https://api.adzuna.com/v1/api/jobs/{country}/search/{page}"


def fetch(
    what: str,
    country: str = "us",
    where: str = "",
    app_id: str | None = None,
    app_key: str | None = None,
    max_pages: int = 1,
    results_per_page: int = 50,
    distance: int | None = None,
    max_days_old: int | None = None,
    what_or: str = "",
    title_only: str = "",
) -> list[Job]:
    """Search Adzuna.

    `what` treats multiple words as *all must match*, which makes a long
    German compound phrase very restrictive. `what_or` matches any of the
    words instead, and `distance` widens the radius around `where` — both
    matter a lot for a small city.
    """
    app_id = app_id or os.environ.get("ADZUNA_APP_ID")
    app_key = app_key or os.environ.get("ADZUNA_APP_KEY")
    if not app_id or not app_key:
        raise SourceError(
            "Adzuna needs app_id and app_key — set them under sources.adzuna "
            "in config.yaml, or as ADZUNA_APP_ID / ADZUNA_APP_KEY."
        )

    jobs: list[Job] = []
    for page in range(1, max_pages + 1):
        params = {
            "app_id": app_id,
            "app_key": app_key,
            "results_per_page": results_per_page,
            "what": what,
            "content-type": "application/json",
        }
        if where:
            params["where"] = where
        if distance is not None:
            params["distance"] = distance
        if max_days_old is not None:
            params["max_days_old"] = max_days_old
        if what_or:
            params["what_or"] = what_or
        if title_only:
            params["title_only"] = title_only

        data = fetch_json(API.format(country=country, page=page), params=params)
        if not isinstance(data, dict):
            raise SourceError("unexpected Adzuna payload")

        results = data.get("results") or []
        if not results:
            break
        for item in results:
            try:
                jobs.append(_parse(item))
            except (KeyError, TypeError) as exc:
                log.warning("adzuna: skipping malformed job: %s", exc)
    return jobs


def _parse(item: dict) -> Job:
    location = (item.get("location") or {}).get("display_name", "") or ""
    company = (item.get("company") or {}).get("display_name", "") or "unknown"

    def _int(value):
        return int(value) if isinstance(value, (int, float)) else None

    return Job(
        source="adzuna",
        source_id=str(item["id"]),
        company=company,
        title=(item.get("title") or "").strip(),
        url=item.get("redirect_url", ""),
        location=location,
        description=strip_html(item.get("description", "")),
        remote="remote" in location.lower(),
        salary_min=_int(item.get("salary_min")),
        salary_max=_int(item.get("salary_max")),
        posted_at=item.get("created"),
        raw=item,
    )


# --- full descriptions -----------------------------------------------------
#
# The search API cuts every description to about 500 characters and ends it
# with an ellipsis — far too little to tailor a resume from. The full text is
# on the listing page, but that page sits behind a bot check that answers 403
# to plain HTTP and to a headless browser alike. A visible browser gets
# through, so that is what `read_description` expects to be handed.

API_DESCRIPTION_LIMIT = 500

_ADZUNA_HOST = re.compile(r"https?://(?:www\.)?(adzuna\.[a-z.]+)/", re.I)

# The heading Adzuna puts above the text, which is not part of the posting.
_BODY_HEADINGS = {"description", "beschreibung", "stellenbeschreibung"}


def is_truncated(description: str | None) -> bool:
    """True for a description the search API cut short."""
    text = (description or "").rstrip()
    return (
        len(text) <= API_DESCRIPTION_LIMIT + 20
        and text.endswith(("…", "..."))
    )


def detail_url(url: str, source_id: str) -> str | None:
    """The listing page for a job, on the same Adzuna country site.

    Stored URLs are either `/details/<id>` or a `/land/ad/<id>` redirect
    carrying a signed token; the details page is the one with the text.
    """
    match = _ADZUNA_HOST.match(url or "")
    if not match or not str(source_id or "").isdigit():
        return None
    return f"https://www.{match.group(1).lower()}/details/{source_id}"


def clean_body(text: str) -> str:
    """Tidy the listing's text: drop Adzuna's heading, collapse blank runs."""
    lines = [line.strip() for line in (text or "").splitlines()]
    while lines and (not lines[0] or lines[0].lower().rstrip(":") in _BODY_HEADINGS):
        lines.pop(0)
    out: list[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()


def read_description(page, url: str, timeout_ms: int = 20_000) -> str:
    """Open a listing in a Playwright page and return its full description.

    Raises SourceError when the page is blocked, gone, or has no body.
    """
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    except Exception as exc:
        raise SourceError(f"could not load {url}: {str(exc)[:80]}") from exc
    if response is not None and response.status == 403:
        raise SourceError("Adzuna refused the request (bot check) — needs a visible browser")
    if response is not None and response.status == 404:
        raise NotFound(f"{url} is gone")

    body = page.locator("section.adp-body").first
    try:
        body.wait_for(state="attached", timeout=timeout_ms)
        text = clean_body(body.inner_text())
    except Exception as exc:
        raise SourceError(f"no description on {url} — the listing may have expired") from exc
    if not text:
        raise SourceError(f"empty description on {url}")
    return text
