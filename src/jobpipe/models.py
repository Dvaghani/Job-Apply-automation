"""Normalized job posting shared by every source."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

# Status lifecycle. A job only ever moves forward through these.
STATUS_NEW = "new"            # ingested, not yet scored
STATUS_SCORED = "scored"      # has a fit score, waiting in the review queue
STATUS_APPROVED = "approved"  # I said yes — ready to tailor and apply
STATUS_REJECTED = "rejected"  # I said no, or a hard filter killed it
STATUS_APPLIED = "applied"    # submitted

ALL_STATUSES = (
    STATUS_NEW,
    STATUS_SCORED,
    STATUS_APPROVED,
    STATUS_REJECTED,
    STATUS_APPLIED,
)

_WHITESPACE = re.compile(r"\s+")
_TAG = re.compile(r"<[^>]+>")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_UNNAMED = ("unknown", "unbekannt")


def clean_text(value):
    """Drop what can be in a Python string and nowhere else.

    JSON may escape half of a surrogate pair, when a service cuts a text
    through the middle of an emoji. The result decodes fine and then fails in
    SQLite, on a command line or in a file, long after the cause. NUL and the
    other control characters fail in the last two as well.
    """
    if isinstance(value, str):
        # UTF-16 joins the halves that do belong together and drops the rest.
        whole = value.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "ignore")
        return _CONTROL.sub("", whole)
    if isinstance(value, dict):
        return {clean_text(k): clean_text(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clean_text(item) for item in value]
    return value
# Trailing noise companies append to titles. Two shapes, both common:
#   a bracketed suffix of any content — "(Bengaluru, India)", "[L5]" — which
#   is nearly always office or level; and a dash/comma suffix naming a
#   work arrangement or region — "- US", ", Remote".
_TITLE_BRACKET = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]\s*$")
_TITLE_SUFFIX = re.compile(r"[\-–—,]\s*(remote|hybrid|on-?site|us|usa|emea|uk)\b.*$", re.I)


def strip_html(raw: str) -> str:
    """Crude HTML -> text. Good enough for feeding a description to an LLM."""
    if not raw:
        return ""
    text = raw.replace("&nbsp;", " ").replace("&amp;", "&")
    text = text.replace("&lt;", "<").replace("&gt;", ">").replace("&#39;", "'")
    text = text.replace("&quot;", '"')
    text = _TAG.sub(" ", text)
    return _WHITESPACE.sub(" ", text).strip()


def normalize_title(title: str) -> str:
    """Lowercase a title and drop trailing location/level noise, for dedup."""
    cleaned = title or ""
    # Repeat: a title can carry several, e.g. "Engineer (Backend) (Remote)".
    while True:
        stripped = _TITLE_BRACKET.sub("", cleaned)
        if stripped == cleaned:
            break
        cleaned = stripped
    cleaned = _TITLE_SUFFIX.sub("", cleaned)
    return _WHITESPACE.sub(" ", cleaned).strip().lower()


def normalize_company(company: str) -> str:
    """Lowercase a company name and drop legal suffixes, for dedup."""
    name = (company or "").strip().lower()
    name = re.sub(r"[.,]", "", name)
    name = re.sub(r"\b(inc|llc|ltd|limited|corp|corporation|gmbh|co)\b", "", name)
    return _WHITESPACE.sub(" ", name).strip()


def stated_company(company: str | None) -> str:
    """The employer's name, or "" when the posting never gave one.

    Sources file a posting without one under "unknown" or "unbekannt",
    sometimes with its address behind it, to keep such jobs apart. That label
    is for the review queue: printed as a letter's recipient it would go out
    to an employer.
    """
    name = (company or "").strip()
    lower = name.lower()
    if lower in _UNNAMED or any(lower.startswith(f"{word} (") for word in _UNNAMED):
        return ""
    return name


@dataclass
class Job:
    """A posting, normalized across sources.

    `source` and `source_id` together identify the posting upstream;
    `fingerprint` identifies the *role* so the same job listed on two
    boards collapses into one row.
    """

    source: str
    source_id: str
    company: str
    title: str
    url: str
    location: str = ""
    description: str = ""
    remote: bool = False
    salary_min: int | None = None
    salary_max: int | None = None
    posted_at: str | None = None  # ISO 8601
    # The job board a scraper found it on (StepStone, Indeed …), when the
    # source is not itself one board.
    board: str = ""
    raw: dict = field(default_factory=dict)

    def fingerprint(self) -> str:
        """Stable hash of (company, title) — the dedup key.

        Location is deliberately excluded: the same role posted to three
        offices is one decision for me, not three.
        """
        basis = f"{normalize_company(self.company)}|{normalize_title(self.title)}"
        return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]

    def is_remote(self) -> bool:
        """True if the posting looks remote, from either flag or location text."""
        if self.remote:
            return True
        return "remote" in (self.location or "").lower()


def manual_job(
    title: str, description: str, company: str = "", url: str = "", location: str = ""
) -> Job:
    """A Job built from text you pasted in, rather than fetched from a board."""
    job = Job(
        source="manual",
        source_id="",
        company=(company or "").strip() or "unknown",
        title=(title or "").strip(),
        url=(url or "").strip(),
        location=(location or "").strip(),
        description=(description or "").strip(),
    )
    # Nothing upstream identifies it, so the role itself does.
    job.source_id = job.fingerprint()
    return job


# A job the company never advertised: you write to them unasked (in German,
# an Initiativbewerbung). Tailoring and the cover letter read this source and
# stop talking about "the posting".
SOURCE_UNSOLICITED = "unsolicited"

UNSOLICITED_HEADER = "Unsolicited application — the company has not advertised this role."
COMPANY_HEADING = "## About the company"
ROLE_HEADING = "## The role I am aiming for"


def unsolicited_job(
    title: str, company: str, company_info: str = "", description: str = "",
    contact: str = "", url: str = "", location: str = "",
) -> Job:
    """A Job for an unsolicited application, from what you collected yourself.

    The company profile and the role you have in mind go into the
    description under headings of their own, so everything downstream —
    scoring, tailoring, the fact check — reads them as it reads a posting.
    """
    parts = [UNSOLICITED_HEADER]
    if (contact or "").strip():
        parts.append(f"Contact person: {contact.strip()}")
    if (company_info or "").strip():
        parts.append(f"{COMPANY_HEADING}\n\n{company_info.strip()}")
    if (description or "").strip():
        parts.append(f"{ROLE_HEADING}\n\n{description.strip()}")
    job = manual_job(title, "\n\n".join(parts), company, url, location)
    job.source = SOURCE_UNSOLICITED
    return job


def is_unsolicited(row) -> bool:
    """True for a job added as an unsolicited application."""
    try:
        return (row["source"] or "") == SOURCE_UNSOLICITED
    except (KeyError, IndexError, TypeError):
        return False


# Job boards a scraper may have found a posting on, by a part of their address.
BOARDS = (
    ("stepstone.", "StepStone"), ("indeed.", "Indeed"), ("xing.com", "XING"),
    ("linkedin.com", "LinkedIn"), ("glassdoor.", "Glassdoor"), ("join.com", "JOIN"),
    ("arbeitsagentur.de", "Arbeitsagentur"), ("monster.", "Monster"),
    ("stellenanzeigen.de", "Stellenanzeigen.de"), ("jobware.de", "Jobware"),
    ("kununu.com", "kununu"), ("karriere.at", "karriere.at"), ("jobs.ch", "jobs.ch"),
    ("ziprecruiter.", "ZipRecruiter"), ("totaljobs.", "Totaljobs"), ("reed.co.uk", "Reed"),
    ("workable.com", "Workable"), ("greenhouse.io", "Greenhouse"), ("grnh.se", "Greenhouse"),
    ("lever.co", "Lever"), ("ashbyhq.com", "Ashby"), ("smartrecruiters.com", "SmartRecruiters"),
    ("personio.", "Personio"), ("softgarden.", "softgarden"), ("gohiring.com", "GoHiring"),
)


def board_from_url(url: str | None) -> str:
    """The job board an address belongs to, or "" for an employer's own site."""
    host = re.sub(r"^[a-z]+://", "", (url or "").lower()).split("/", 1)[0]
    for part, name in BOARDS:
        if part in host:
            return name
    return ""


def board_name(named: str) -> str:
    """A board as a scraper names it ("stepstone", "Indeed") in its usual spelling."""
    key = re.sub(r"[^a-z0-9]", "", named.lower())
    for part, name in BOARDS:
        if key in (re.sub(r"[^a-z0-9]", "", name.lower()), part.split(".")[0]):
            return name
    return board_from_url(named) or named


def found_on(row) -> str:
    """Where a job was found, for people: "StepStone" or the source's name."""
    board = (row["board"] if "board" in row.keys() else "") or ""  # noqa: SIM118
    if row["source"] == "mcp":
        return board or board_from_url(row["url"]) or "MCP scraper"
    return board or row["source"]


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
