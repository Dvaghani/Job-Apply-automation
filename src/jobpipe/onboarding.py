"""First run: upload a resume, have a model read it, review, save.

A fresh clone used to be a wall of hand-copied files — config.yaml,
profile.md, resume.json, applicant.yaml — before the server would even
start. Now the server starts, detects which AI backends this machine can
actually reach (Claude CLI, Antigravity/Gemini CLI, Anthropic API key,
Gemini API key), and walks the user through one upload:

    upload (PDF/DOCX/TXT/MD/JSON) or paste
      -> extract text
      -> model converts it to JSON Resume, inventing nothing
      -> review screen: everything extracted, editable
      -> save resume.json + profile.md + applicant.yaml

The review step is not decoration. A parser that quietly drops a job or
misreads a date poisons every tailored document after it, so nothing is
saved until the user has seen it and pressed Save.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, BeforeValidator, Field

from . import llm
from .config import ConfigError, canonical_backend
from .resume import SUBJECT, where

log = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_TEXT_CHARS = 60_000
MAX_LINKS = 30
SUPPORTED = (".pdf", ".docx", ".txt", ".md", ".json")


class OnboardingError(RuntimeError):
    pass


# -- which models can this machine reach? ---------------------------------

def detect_backends(config=None) -> list[dict]:
    """Every backend, whether it looks usable here, and how to fix it.

    Detection is presence, not proof: a CLI on PATH may still be signed
    out. The parse call is the real test, and its error says so.
    """
    current = canonical_backend(config.backend) if getattr(config, "backend", "") else ""
    out = [
        {
            "id": "claude-cli", "label": "Claude (Claude Code CLI)",
            "available": bool(shutil.which("claude")),
            "detail": "Runs on a Claude Pro/Max plan. No API key.",
            "fix": "Install Claude Code and run `claude` once to sign in.",
        },
        {
            "id": "antigravity", "label": "Gemini (Antigravity CLI)",
            "available": bool(shutil.which("agy")),
            "detail": "Runs Gemini on a signed-in Google account. No API key.",
            "fix": "Install the Antigravity CLI and run `agy` once to sign in.",
        },
        {
            "id": "api", "label": "Claude (Anthropic API)",
            "available": bool(llm.env_key("ANTHROPIC_API_KEY")),
            "detail": "Needs ANTHROPIC_API_KEY and API credits.",
            "fix": "Set ANTHROPIC_API_KEY in the environment.",
        },
        {
            "id": "gemini", "label": "Gemini (Google AI API)",
            "available": bool(llm.env_key("GEMINI_API_KEY", "GOOGLE_API_KEY")),
            "detail": "Needs GEMINI_API_KEY.",
            "fix": "Set GEMINI_API_KEY in the environment.",
        },
    ]
    for entry in out:
        entry["selected"] = entry["id"] == current
    return out


def first_available(config=None) -> str | None:
    for entry in detect_backends(config):
        if entry["available"]:
            return entry["id"]
    return None


# -- text extraction -------------------------------------------------------

def _pdf_links(reader) -> list[str]:
    """The addresses behind a PDF's clickable text."""
    found = []
    for page in reader.pages:
        for note in page.get("/Annots") or []:
            action = note.get_object().get("/A")
            uri = action.get_object().get("/URI") if action is not None else None
            if uri is not None:
                found.append(str(uri))
    return found


def _with_links(text: str, links: list[str]) -> str:
    """The text, plus the web links it does not spell out.

    A resume often prints "Portfolio" and keeps the address in the link, so
    the text alone would lose the candidate's website.
    """
    web = [u.strip() for u in links if re.match(r"https?://\S+$", u.strip(), re.I)]
    new = [u for u in dict.fromkeys(web)
           if re.sub(r"^https?://(www\.)?|/$", "", u) not in text][:MAX_LINKS]
    if not new:
        return text
    return text + "\n\nLinks behind clickable text in this document:\n" + "\n".join(new)


def extract_text(filename: str, data: bytes) -> str:
    suffix = Path(filename or "").suffix.lower()
    if suffix not in SUPPORTED:
        raise OnboardingError(
            f"Unsupported file type {suffix or '(none)'} — "
            f"upload one of: {', '.join(SUPPORTED)}"
        )
    if len(data) > MAX_UPLOAD_BYTES:
        raise OnboardingError("That file is over 10 MB — a resume should not be.")
    links: list[str] = []

    if suffix == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise OnboardingError(
                "PDF support needs pypdf — pip install pypdf, or paste the text."
            ) from exc
        try:
            reader = PdfReader(io.BytesIO(data))
            text = "\n".join((page.extract_text() or "") for page in reader.pages)
        except Exception as exc:
            raise OnboardingError(f"Could not read that PDF: {exc}") from exc
        try:
            links = _pdf_links(reader)
        except Exception as exc:  # a malformed link must not cost the resume
            log.warning("could not read the links in that PDF: %s", exc)
    elif suffix == ".docx":
        try:
            import docx
        except ImportError as exc:
            raise OnboardingError(
                "DOCX support needs python-docx — pip install python-docx, "
                "or paste the text."
            ) from exc
        try:
            document = docx.Document(io.BytesIO(data))
            lines = [p.text for p in document.paragraphs]
            for table in document.tables:
                for row in table.rows:
                    lines.append(" | ".join(cell.text for cell in row.cells))
            links = [rel.target_ref for rel in document.part.rels.values()
                     if rel.reltype.endswith("/hyperlink")]
            text = "\n".join(lines)
        except Exception as exc:
            raise OnboardingError(f"Could not read that DOCX: {exc}") from exc
    else:
        text = data.decode("utf-8", errors="replace")

    text = text.strip()
    if len(text) < 80:
        raise OnboardingError(
            "Almost no text came out of that file. If it is a scanned PDF, "
            "paste the resume text instead."
        )
    return _with_links(text[:MAX_TEXT_CHARS], links)


# -- the shape the model must return (JSON Resume) -------------------------

# JSON Resume files written elsewhere give a place as {"city", "country"} and a
# link as {"url"}. Both are read, and stored the way this app prints them.
Place = Annotated[str, BeforeValidator(where)]


def _urls(links) -> list:
    links = links if isinstance(links, list) else [links]
    return [str(x.get("url") or "") if isinstance(x, dict) else x for x in links if x]


Links = Annotated[list[str], BeforeValidator(_urls)]


class Basics(BaseModel):
    name: str = ""
    label: str = Field(default="", description="Headline / current title")
    email: str = ""
    phone: str = ""
    url: str = Field(
        default="",
        description="The candidate's own website or portfolio, e.g. "
        "https://name.dev or https://name.github.io. Empty if there is none. "
        "Never a LinkedIn, Xing or GitHub profile, an employer or a project",
    )
    summary: str = ""
    location: dict = Field(
        default_factory=dict,
        description='{"address", "postalCode", "city", "region", "country"}, as far as stated',
    )
    image: str = Field(default="", description="Leave empty")
    profiles: list[dict] = Field(
        default_factory=list,
        description='LinkedIn, Xing, GitHub and similar, each {"network", "url"}',
    )


class WorkEntry(BaseModel):
    name: str = Field(default="", description="Employer")
    position: str = ""
    location: Place = ""
    startDate: str = Field(default="", description="YYYY-MM if known")
    endDate: str = Field(default="", description="YYYY-MM, or empty if current")
    summary: str = Field(
        default="", description="A paragraph above the bullets, if the resume has one")
    highlights: list[str] = Field(
        default_factory=list,
        description="Every accomplishment bullet, in the resume's own words",
    )


class EducationEntry(BaseModel):
    institution: str = ""
    area: str = ""
    studyType: str = ""
    startDate: str = ""
    endDate: str = ""
    location: Place = ""
    score: str = Field(default="", description="Final grade or GPA, as stated")
    courses: list[str] = Field(default_factory=list)
    summary: str = Field(default="", description="Thesis or other remarks")


class SkillGroup(BaseModel):
    name: str = ""
    keywords: list[str] = Field(default_factory=list)


class ProjectEntry(BaseModel):
    name: str = ""
    description: str = Field(
        default="",
        description="What it is, in one line. Never dates or links: they have their own fields",
    )
    startDate: str = Field(default="", description="YYYY-MM or YYYY; empty if only one date")
    endDate: str = Field(default="", description="YYYY-MM or YYYY; a single date goes here")
    url: str = Field(default="", description="Its main link")
    links: Links = Field(
        default_factory=list, description="Every further link: demo, repository, package, paper")
    keywords: list[str] = Field(default_factory=list)
    highlights: list[str] = Field(default_factory=list)


class LanguageEntry(BaseModel):
    language: str = ""
    fluency: str = ""


class InterestEntry(BaseModel):
    name: str = ""
    keywords: list[str] = Field(default_factory=list)


class CertificateEntry(BaseModel):
    name: str = ""
    issuer: str = ""
    date: str = Field(default="", description="YYYY-MM or YYYY")
    url: str = ""


class AwardEntry(BaseModel):
    title: str = ""
    awarder: str = ""
    date: str = Field(default="", description="YYYY-MM or YYYY")
    summary: str = ""


class PublicationEntry(BaseModel):
    name: str = ""
    publisher: str = ""
    releaseDate: str = Field(default="", description="YYYY-MM or YYYY")
    url: str = ""


class VolunteerEntry(BaseModel):
    position: str = ""
    organization: str = ""
    startDate: str = ""
    endDate: str = ""
    highlights: list[str] = Field(default_factory=list)


class ParsedResume(BaseModel):
    basics: Basics = Field(default_factory=Basics)
    work: list[WorkEntry] = Field(default_factory=list)
    education: list[EducationEntry] = Field(default_factory=list)
    skills: list[SkillGroup] = Field(default_factory=list)
    projects: list[ProjectEntry] = Field(default_factory=list)
    languages: list[LanguageEntry] = Field(default_factory=list)
    interests: list[InterestEntry] = Field(
        default_factory=list, description="Hobbies and interests, only if the resume lists them")
    certificates: list[CertificateEntry] = Field(default_factory=list)
    awards: list[AwardEntry] = Field(default_factory=list)
    publications: list[PublicationEntry] = Field(default_factory=list)
    volunteer: list[VolunteerEntry] = Field(default_factory=list)


def checked(resume: dict) -> dict:
    """The resume in the parser's shape, keeping what that shape has no field
    for. A master edited by hand may hold more (`highlightGroups`), and saving
    it again must not quietly delete that."""
    return _with_unknown(ParsedResume.model_validate(resume).model_dump(), resume)


def _with_unknown(known, given):
    if isinstance(known, dict) and isinstance(given, dict):
        return {
            **{k: _with_unknown(v, given.get(k)) for k, v in known.items()},
            **{k: v for k, v in given.items() if k not in known},
        }
    if isinstance(known, list) and isinstance(given, list) and len(known) == len(given):
        return [_with_unknown(k, g) for k, g in zip(known, given)]
    return known


PARSE_SYSTEM = """You convert a resume into structured JSON. Transcribe, do \
not improve: every fact, date, number and bullet must come from the resume \
text, in its own words where possible. Invent nothing — no metric, tool, \
title or date that is not stated. Leave a field empty rather than guessing. \
Keep every work bullet as its own highlight; do not merge or drop any. \
Dates as YYYY-MM when the month is stated, YYYY when only the year is. Put \
every fact in the field made for it: a project's dates and links never go into \
its description, certificates and awards have lists of their own. A skill with \
a list in brackets, like "CI/CD (GitHub Actions, GitLab CI)", is one skill."""


def parse_resume_text(backend, text: str) -> dict:
    """Resume text -> JSON Resume dict, via the chosen model backend."""
    text = (text or "").strip()
    if len(text) < 80:
        raise OnboardingError("That is too short to be a resume.")
    # A JSON Resume upload needs no model at all.
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict) and (data.get("basics") or data.get("work")):
            return checked(data)
    parsed = backend.complete(
        PARSE_SYSTEM,
        f"<resume>\n{text[:MAX_TEXT_CHARS]}\n</resume>\n\n"
        "Convert this resume to the JSON structure.",
        ParsedResume,
        max_tokens=12000,
    )
    result = parsed.model_dump()
    try:
        result["basics"]["url"] = normal_website(result["basics"]["url"])
    except OnboardingError:  # "none", "n/a": the review page shows it empty
        result["basics"]["url"] = ""
    return result


def backend_for(config, backend_id: str | None):
    """Build a backend by id, or the config's, or the first one detected."""
    chosen = (backend_id or "").strip().lower()
    if not chosen or chosen == "auto":
        chosen = first_available(config) or (config.backend or "claude-cli")
    proxy = _ConfigProxy(config, chosen)
    return llm.build(proxy), chosen


class _ConfigProxy:
    """Config with the backend swapped, without mutating the real one."""

    def __init__(self, config, backend: str):
        self._config = config
        self.backend = backend

    def __getattr__(self, name):
        return getattr(self._config, name)


# -- saving: one upload sets up the whole pipeline -------------------------

def _profile_markdown(resume: dict) -> str:
    basics = resume.get("basics") or {}
    lines = [f"# {basics.get('name') or 'Candidate'}"]
    if basics.get("label"):
        lines.append(f"\n{basics['label']}")
    if basics.get("summary"):
        lines.append(f"\n{basics['summary']}")
    if resume.get("work"):
        lines.append("\n## Experience")
        for role in resume["work"]:
            dates = " – ".join(
                filter(None, [role.get("startDate"), role.get("endDate") or "Present"])
            )
            lines.append(
                f"\n### {role.get('position','')} — {role.get('name','')} ({dates})"
            )
            lines += [f"- {h}" for h in role.get("highlights") or []]
    if resume.get("projects"):
        lines.append("\n## Projects")
        for project in resume["projects"]:
            lines.append(f"\n### {project.get('name','')}")
            if project.get("description"):
                lines.append(project["description"])
            lines += [f"- {h}" for h in project.get("highlights") or []]
    if resume.get("skills"):
        lines.append("\n## Skills")
        for group in resume["skills"]:
            keywords = ", ".join(group.get("keywords") or [])
            lines.append(f"- **{group.get('name','')}**: {keywords}")
    if resume.get("education"):
        lines.append("\n## Education")
        for edu in resume["education"]:
            lines.append(
                f"- {edu.get('studyType','')} {edu.get('area','')}, "
                f"{edu.get('institution','')} ({edu.get('endDate','')})"
            )
    for key, title in (("certificates", "Certificates"), ("awards", "Awards")):
        if resume.get(key):
            lines.append(f"\n## {title}")
            lines += [
                "- " + ", ".join(str(v) for v in entry.values() if v and isinstance(v, str))
                for entry in resume[key]
            ]
    if resume.get("languages"):
        lines.append("\n## Languages")
        lines += [
            f"- {lang.get('language','')}: {lang.get('fluency','')}"
            for lang in resume["languages"]
        ]
    lines.append(
        "\n## Gaps\n\n<!-- Add what you do NOT have (e.g. German level, "
        "clouds you have not used). Honest gaps make scores better. -->\n"
    )
    return "\n".join(lines) + "\n"


def _applicant_yaml(resume: dict) -> str:
    return yaml.safe_dump(
        {"fields": _applicant_fields(resume), "answers": {}, "fill_self_identification": False},
        sort_keys=False, allow_unicode=True,
    )


def _refreshed_applicant(text: str, resume: dict) -> str:
    """applicant.yaml with what comes from the resume taken from the new one.

    Everything else in it (answers to form questions, fields typed in by
    hand) stays, comments included. A detail the new resume lacks keeps its
    old value: a resume without a phone number does not mean the phone is gone.
    """
    from io import StringIO

    from ruamel.yaml import YAML

    round_trip = YAML()
    round_trip.preserve_quotes = True
    data = round_trip.load(text) or {}
    if not isinstance(data, dict):
        raise OnboardingError("applicant.yaml is not a mapping; fix it by hand first.")
    fields = data.get("fields")
    if not isinstance(fields, dict):
        fields = data["fields"] = {}
    fields.update(_applicant_fields(resume))
    out = StringIO()
    round_trip.dump(data, out)
    return out.getvalue()


def _applicant_fields(resume: dict) -> dict:
    """What a form asks for that the resume answers."""
    basics = resume.get("basics") or {}
    name = (basics.get("name") or "").strip()
    first, _, last = name.partition(" ")
    location = basics.get("location") or {}
    city = location.get("city", "") if isinstance(location, dict) else ""
    region = location.get("region", "") if isinstance(location, dict) else ""
    country = location.get("countryCode", "") if isinstance(location, dict) else ""
    profiles = {
        str(p.get("network", "")).lower(): p.get("url", "")
        for p in basics.get("profiles") or [] if isinstance(p, dict)
    }
    work = resume.get("work") or []
    fields = {
        "first_name": first,
        "last_name": last,
        "email": basics.get("email", ""),
        "phone": basics.get("phone", ""),
        "location": ", ".join(filter(None, [city, region, country])),
        "city": city,
        "linkedin": profiles.get("linkedin", ""),
        "github": profiles.get("github", ""),
        "portfolio": basics.get("url", ""),
        "current_company": work[0].get("name", "") if work else "",
        "current_title": basics.get("label")
        or (work[0].get("position", "") if work else ""),
    }
    return {k: v for k, v in fields.items() if v}


def _atomic_write(
    path: Path, content: bytes | str, *, mode_from: Path | None = None
) -> None:
    if str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    tmp = Path(tmp_name)
    try:
        try:
            handle = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
        data = content.encode("utf-8") if isinstance(content, str) else content
        with handle:
            handle.write(data)
        source = mode_from if mode_from is not None and mode_from.exists() else path
        if source.exists():
            shutil.copymode(source, tmp)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def keep_interests(config, resume: dict) -> dict:
    """An uploaded resume without interests starts from the ones saved before.

    Most resumes list none, so a new upload would silently drop what was
    typed in by hand. The review page shows them, where they can be cleared.
    """
    if resume.get("interests"):
        return resume
    try:
        saved = json.loads(Path(config.resume_path).read_text(encoding="utf-8"))
        before = ParsedResume.model_validate({"interests": saved.get("interests") or []})
    except (OSError, ValueError, AttributeError):  # none yet, or unreadable
        return resume
    return {**resume, "interests": before.model_dump()["interests"]}


def save_resume(config, resume: dict) -> dict:
    """Write resume.json, profile.md and applicant.yaml. Backs up first.

    An existing master is kept as resume.json.bak — re-uploading must never
    silently destroy the version every tailored document was built from.
    """
    if not isinstance(resume, dict) or not (resume.get("basics") or {}).get("name"):
        raise OnboardingError("The resume needs at least a name before saving.")
    if not resume.get("work"):
        raise OnboardingError(
            "No work experience in there yet — add at least one role, "
            "or tailoring has nothing to work from."
        )
    # Validate through the same shape the parser returns.
    resume = checked(resume)
    resume["basics"]["url"] = normal_website(resume["basics"]["url"])

    written = []
    resume_path = Path(config.resume_path)
    if resume_path.exists():
        backup = resume_path.with_suffix(resume_path.suffix + ".bak")
        _atomic_write(backup, resume_path.read_bytes(), mode_from=resume_path)
        written.append(str(backup))
    _atomic_write(
        resume_path, json.dumps(resume, indent=2, ensure_ascii=False) + "\n"
    )
    written.append(str(resume_path))

    profile_path = Path(config.profile_path)
    _atomic_write(profile_path, _profile_markdown(resume))
    written.append(str(profile_path))

    # A new upload refreshes what forms are filled with, too: an old phone
    # number or job title would otherwise go on being typed into them.
    applicant_path = Path(config.applicant_path)
    if applicant_path.exists():
        before = applicant_path.read_text(encoding="utf-8")
        after = _refreshed_applicant(before, resume)
        if after != before:
            backup = applicant_path.with_suffix(applicant_path.suffix + ".bak")
            _atomic_write(backup, before, mode_from=applicant_path)
            _atomic_write(applicant_path, after, mode_from=applicant_path)
            written.append(str(applicant_path))
    else:
        _atomic_write(applicant_path, _applicant_yaml(resume))
        written.append(str(applicant_path))

    return {"ok": True, "written": written, "resume": resume}


def normal_website(raw) -> str:
    """The address as a resume should link it, or an OnboardingError."""
    url = str(raw or "").strip()
    if not url:
        return ""
    if "://" not in url:
        url = "https://" + url
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        host = ""
    if "." not in host.strip(".") or parts.scheme not in ("http", "https") \
            or re.search(r"\s", url) or len(url) > 300:
        raise OnboardingError("The website is not a web address like https://yourname.dev")
    return url


def save_website(config, raw) -> dict:
    """Put the personal website into every master resume there is.

    Only that one field changes, so a German master keeps its own text and
    neither file loses anything the upload form does not know about.
    """
    url = normal_website(raw)
    paths = [Path(config.resume_path)]
    for language in SUBJECT:
        try:
            path = Path(config.resume_for(language))
        except ConfigError:
            continue  # no master in that language
        if path not in paths and path.exists():
            paths.append(path)

    masters = []
    for path in paths:  # read them all first: one bad file changes none
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise OnboardingError(f"Could not read {path.name}: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("basics"), dict):
            raise OnboardingError(f"{path.name} has no contact details to add it to")
        masters.append((path, data))
    for path, data in masters:
        data["basics"]["url"] = url
        _atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return {"website": url, "written": [path.name for path, _ in masters]}


def is_onboarded(config) -> bool:
    return Path(config.resume_path).exists()
