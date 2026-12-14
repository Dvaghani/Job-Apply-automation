"""Master resume: load, validate, render.

The master lives in JSON Resume format (https://jsonresume.org/schema/) —
a widely used, structured, machine-readable shape. Structure matters here:
tailoring selects and rewrites individual bullets, and that only works if
the bullets are addressable.
"""

from __future__ import annotations

import base64
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from .models import stated_company


log = logging.getLogger(__name__)


class ResumeError(RuntimeError):
    pass


# What both pdflatex and a browser can place on the page.
PHOTO_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}

# Section headings per output language. A German resume under English
# headings reads as a translation accident, and "Present" in a date range
# gives it away immediately.
HEADINGS = {
    "en": {
        "summary": "Summary", "experience": "Professional Experience", "projects": "Projects",
        "skills": "Technical Skills", "education": "Education", "languages": "Languages",
        "interests": "Interests", "present": "Present",
    },
    "de": {
        "summary": "Profil", "experience": "Berufserfahrung", "projects": "Projekte",
        "skills": "Technische Kenntnisse", "education": "Akademische Ausbildung", "languages": "Sprachen",
        "interests": "Interessen", "present": "heute",
    },
}


# The order every format prints them in. A section with nothing in it is left
# out, heading included.
SECTION_ORDER = (
    "summary", "skills", "experience", "projects", "education", "languages",
    "interests",
)


def headings(language: str) -> dict:
    return HEADINGS.get(language, HEADINGS["en"])


@dataclass
class Role:
    """One `work` entry, with its highlights addressable by index."""

    index: int
    name: str
    position: str
    start: str = ""
    end: str = ""
    location: str = ""
    highlights: list[str] = None  # type: ignore[assignment]
    # (name, index of its first bullet) for a role split into named blocks of
    # work. The highlights stay one flat list, so a bullet's index still
    # addresses it the way tailoring and verification expect.
    groups: list[tuple[str, int]] = None  # type: ignore[assignment]

    def __post_init__(self):
        if self.highlights is None:
            self.highlights = []
        if self.groups is None:
            self.groups = []

    @property
    def dates(self) -> str:
        if self.start and self.end:
            return f"{self.start} – {self.end}"
        if self.start:
            return f"{self.start} – Present"
        return self.end or ""


@dataclass
class Resume:
    basics: dict
    roles: list[Role]
    education: list[dict]
    skills: list[dict]
    projects: list[dict]
    raw: dict
    # Defaulted so it trails `raw`: appending here keeps every existing
    # positional construction of Resume working.
    languages: list[dict] = field(default_factory=list)
    # Where the master was read from: `basics.image` is relative to it.
    source: Path | None = None

    @property
    def name(self) -> str:
        return self.basics.get("name", "")

    @property
    def photo_path(self) -> Path | None:
        """The headshot named by `basics.image`, if it can be printed."""
        image = str(self.basics.get("image") or "").strip()
        if not image:
            return None
        path = Path(image)
        if not path.is_absolute() and self.source is not None:
            path = self.source.parent / path
        if not path.is_file() or path.suffix.lower() not in PHOTO_TYPES:
            log.warning("basics.image %s is not a usable photo; leaving it out", image)
            return None
        return path

    @property
    def photo_file(self) -> str:
        """The photo's name beside the .tex that includes it."""
        path = self.photo_path
        return f"photo{path.suffix.lower()}" if path else ""

    def all_skill_keywords(self) -> list[str]:
        out: list[str] = []
        for group in self.skills:
            out.extend(group.get("keywords") or [])
            if group.get("name"):
                out.append(group["name"])
        return out

    def full_text(self) -> str:
        """Every word in the master, for fabrication checks."""
        return json.dumps(self.raw, ensure_ascii=False)


def load(path: str | Path) -> Resume:
    p = Path(path)
    if not p.exists():
        raise ResumeError(
            f"Resume not found at {p}. Copy resume.example.json to {p} "
            "and fill it in with your real history."
        )
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ResumeError(f"{p} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ResumeError(f"{p} must be a JSON object.")

    work = data.get("work") or []
    if not isinstance(work, list) or not work:
        raise ResumeError(f"{p} has no `work` entries — nothing to tailor.")

    roles = []
    for i, item in enumerate(work):
        if not isinstance(item, dict):
            raise ResumeError(f"{p}: work[{i}] is not an object.")
        highlights = item.get("highlights") or []
        if not isinstance(highlights, list):
            raise ResumeError(f"{p}: work[{i}].highlights must be a list.")
        roles.append(
            Role(
                index=i,
                name=item.get("name") or item.get("company") or "",
                position=item.get("position", ""),
                start=item.get("startDate", ""),
                end=item.get("endDate", ""),
                location=item.get("location", ""),
                highlights=[str(h) for h in highlights],
                groups=[
                    (str(g.get("name") or ""), int(g.get("start") or 0))
                    for g in item.get("highlightGroups") or []
                ],
            )
        )

    if not any(r.highlights for r in roles):
        raise ResumeError(
            f"{p}: no work entry has any `highlights`. Tailoring selects and "
            "rephrases bullets, so there must be bullets to work from."
        )

    return Resume(
        basics=data.get("basics") or {},
        roles=roles,
        education=data.get("education") or [],
        skills=data.get("skills") or [],
        projects=data.get("projects") or [],
        raw=data,
        languages=data.get("languages") or [],
        source=p,
    )


def format_month(value: str, language: str = "en") -> str:
    """Turn "2023-07" into "07/2023". Anything else is passed through.

    A master stores "2023-07" because it is machine-readable; the resume
    prints the numeric form in every language.
    """
    text = (value or "").strip()
    parts = text.split("-")
    if len(parts) < 2:
        return text
    try:
        year, month = int(parts[0]), int(parts[1])
    except ValueError:
        return text
    if not 1 <= month <= 12:
        return text
    return f"{month:02d}/{year}"


def role_dates(role: Role, language: str = "en") -> str:
    """A role's date range, with "Present" in the output language."""
    start = format_month(role.start, language)
    end = format_month(role.end, language)
    if start and end:
        return f"{start} – {end}"
    if start:
        return f"{start} – {headings(language)['present']}"
    return end or ""


# A project heading is one line. A master's `description` is free text and
# tends to collect things no recruiter reads — registered titles, department
# names, submission dates — which then wrap the heading across four italic
# lines and push the real content off the page.
PROJECT_BLURB_CHARS = 90

# An abbreviation ends in a period too — "M.Sc.", "B.E.", "Dr." — so taking
# the first sentence alone can leave a two-word stub. Keep absorbing
# fragments until the blurb is long enough to be a phrase rather than a title.
MIN_BLURB_CHARS = 15

# Bullets per project used to be capped at 3. Every generated resume now
# prints the master's projects in full, so the master itself is the limit.


def project_blurb(description: str) -> str:
    """The one-line qualifier a project heading has room for."""
    text = " ".join((description or "").split())
    if not text:
        return ""
    blurb = ""
    for fragment in re.split(r"(?<=[.!?])\s+", text):
        blurb = f"{blurb} {fragment}".strip()
        if len(blurb) >= MIN_BLURB_CHARS:
            break
    if len(blurb) <= PROJECT_BLURB_CHARS:
        return blurb
    return blurb[:PROJECT_BLURB_CHARS].rsplit(" ", 1)[0].rstrip(",;:—-") + "..."


def resolve_projects(resume: Resume, tailored) -> list[tuple[dict, list[str]]]:
    """The (project, bullets) pairs to render.

    Prefers bullets the model rewrote for this posting, and falls back to the
    master's own text — selection only, verbatim, which cannot introduce a
    claim. Nothing is capped: the resume carries the master's projects whole,
    and `tailor.complete_from_master` has already restored anything the model
    left out.
    """
    tailored_projects = list(getattr(tailored, "projects", None) or [])
    if tailored_projects:
        out = []
        for item in tailored_projects:
            index = item.project_index
            if not 0 <= index < len(resume.projects):
                continue  # reported by verify
            bullets = [b.text for b in item.bullets]
            if bullets:
                out.append((resume.projects[index], bullets))
        if out:
            return out

    projects = resume.projects
    wanted = list(getattr(tailored, "selected_projects", None) or [])
    if wanted:
        # An out-of-range index is dropped here and reported by `verify`;
        # selecting none falls back to all, since an empty Projects section
        # is worse than a long one.
        picked = [resume.projects[i] for i in wanted if 0 <= i < len(resume.projects)]
        projects = picked or resume.projects

    return [(p, list(p.get("highlights") or [])) for p in projects]


def role_bullet_groups(role: Role, bullets: list) -> list[tuple[str, list]]:
    """A role's tailored bullets under the master's named blocks of work.

    Each bullet goes back to the block its `source_index` came from. Blocks
    print in the order the tailoring first reached them, so what it ranked
    highest stays on top; a role with no blocks is one unnamed group.
    """
    if not role.groups:
        return [("", list(bullets))]
    grouped: dict[str, list] = {}
    for bullet in bullets:
        name = role.groups[0][0]
        for candidate, start in role.groups:
            if bullet.source_index >= start:
                name = candidate
        grouped.setdefault(name, []).append(bullet)
    return list(grouped.items())


def contact_links(basics: dict) -> list[dict]:
    """The personal website, then the profiles, as {"network", "url"}.

    An address typed without its scheme gets one: a PDF link to
    "github.com/x" opens as a file beside the PDF, not as a website. One
    listed both as the website and as a profile is shown once.
    """
    entries = [{"network": "Website", "url": basics.get("url")}]
    entries += [p for p in basics.get("profiles") or [] if isinstance(p, dict)]
    links: dict[str, dict] = {}
    for entry in entries:
        url = str(entry.get("url") or "").strip()
        if not url:
            continue
        if not re.match(r"^[a-z][a-z0-9+.-]*:", url, re.I):
            url = "https://" + url.lstrip("/")
        link = {"network": str(entry.get("network") or "").strip(), "url": url}
        # The profile's own entry wins, for its name and icon.
        links[_display_url(url).casefold()] = link
    return list(links.values())


def resume_summary(resume: Resume, tailored) -> str:
    """The summary written for this posting, or the master's own."""
    written = (getattr(tailored, "summary", "") or "").strip()
    return written or str(resume.basics.get("summary") or "").strip()


def render_markdown(resume: Resume, tailored, language: str = "en") -> str:
    """Render a tailored resume to Markdown.

    `tailored` is a `tailor.Tailoring`; only the bullets it selected are
    emitted, in the order it chose.
    """
    h = headings(language)
    b = resume.basics
    lines: list[str] = [f"# {b.get('name', '')}"]

    contact = [b.get("email"), b.get("phone")]
    loc = b.get("location") or {}
    city = ", ".join(x for x in [loc.get("city"), loc.get("region")] if x)
    if city:
        contact.append(city)
    for profile in contact_links(b):
        url = profile["url"]
        # Labeled as plain text, never an icon or a bare unlabeled URL —
        # an ATS parser (and a human skimming) should be able to tell
        # LinkedIn from GitHub from the text alone, no image involved.
        network = profile["network"]
        contact.append(f"{network}: {url}" if network else url)
    contact = [c for c in contact if c]
    if contact:
        lines += ["", " · ".join(contact)]

    header = lines
    parts: dict[str, list[str]] = {name: [] for name in SECTION_ORDER}

    summary = resume_summary(resume, tailored)
    if summary:
        parts["summary"] += ["", "## " + h["summary"], "", summary]

    lines = parts["experience"]
    selected = {r.role_index: r for r in tailored.roles}
    if selected:
        lines += ["", "## " + h["experience"]]
        for role in resume.roles:
            chosen = selected.get(role.index)
            if not chosen or not chosen.bullets:
                continue
            lines += ["", f"### {role.position} — {role.name}"]
            meta = " · ".join(
                x for x in [role_dates(role, language), role.location] if x
            )
            if meta:
                lines += [f"*{meta}*"]
            for name, bullets in role_bullet_groups(role, chosen.bullets):
                lines += [""]
                if name:
                    lines += [f"*{name}*", ""]
                lines += [f"- {bullet.text}" for bullet in bullets]

    # Everything below is copied from the master, not rewritten by the model.
    # That is deliberate: it is the reason these sections need no verification
    # pass — there is no route by which a project or a thesis could acquire a
    # claim you did not write yourself.
    lines = parts["education"]
    if resume.education:
        lines += ["", "## " + h["education"]]
        for edu in resume.education:
            degree = " ".join(
                x for x in [edu.get("studyType"), edu.get("area")] if x
            )
            dates = " – ".join(
                format_month(x, language)
                for x in [edu.get("startDate"), edu.get("endDate")] if x
            )
            entry = f"**{edu.get('institution', '')}**"
            if degree:
                entry += f" — {degree}"
            if dates:
                entry += f" ({dates})"
            lines += ["", entry]
            if edu.get("location"):
                lines += [f"*{edu['location']}*"]
            # The thesis lives here. On a perception or ADAS posting it is
            # often the single most relevant thing on the page, and it was
            # being dropped entirely.
            if edu.get("summary"):
                lines += ["", edu["summary"]]
            if edu.get("highlights"):
                lines += [""]
                lines += [f"- {item}" for item in edu["highlights"]]

    if tailored.selected_skills:
        parts["skills"] += [
            "", "## " + h["skills"], "", ", ".join(tailored.selected_skills)]

    if resume.languages:
        spoken = ", ".join(
            f"{item.get('language', '')} ({item.get('fluency', '')})".replace(" ()", "")
            for item in resume.languages
            if item.get("language")
        )
        if spoken:
            parts["languages"] += ["", "## " + h["languages"], "", spoken]

    lines = parts["projects"]
    entries = resolve_projects(resume, tailored)
    if entries:
        lines += ["", "## " + h["projects"]]
        for project, bullets in entries:
            lines += ["", f"### {project.get('name', '')}"]
            blurb = project_blurb(project.get("description", ""))
            if blurb:
                lines += [f"*{blurb}*"]
            stack = [str(k) for k in project.get("keywords") or [] if k]
            if stack:
                lines += [f"*{', '.join(stack)}*"]
            lines += [""]
            lines += [f"- {item}" for item in bullets]

    interests = resume_interests(resume)
    if interests:
        parts["interests"] += ["", "## " + h["interests"], "", ", ".join(interests)]

    body = [line for name in SECTION_ORDER for line in parts[name]]
    return "\n".join(header + body).strip() + "\n"


HTML_SHELL = """<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8">
<title>{name} — {role}</title>
<style>
  body {{ max-width: 7.5in; margin: 0 auto; padding: 0.5in;
         font: 10pt/1.275 "Open Sans", Arial, sans-serif; color: #000;
         /* Never strand a single line across a page break. */
         orphans: 2; widows: 2; }}
  h1 {{ font-size: 21pt; margin: 0 0 6px; }}
  h2 {{ font-size: 12pt; letter-spacing: 0.03em; clear: both;
        border-bottom: 0.8pt solid #000; padding-bottom: 2px;
        margin: 16px 0 6px; }}
  h3 {{ font-size: 10pt; margin: 9px 0 0; }}
  .photo {{ float: right; width: 97.5pt; height: 97.5pt; border-radius: 6pt;
            margin-left: 14pt; object-fit: cover; }}
  p, li {{ margin: 2px 0; }}
  em {{ font-style: italic; }}
  ul {{ margin: 3px 0 0; padding-left: 16px; }}
  .contact {{ line-height: 1.9; margin-bottom: 2px; }}

  /* A heading alone at the foot of a page, or an entry split from its own
     title, is what makes a generated resume look generated. */
  h2, h3 {{ break-after: avoid; page-break-after: avoid; }}
  h3 + em, h3 + p {{ break-before: avoid; page-break-before: avoid; }}
  li {{ break-inside: avoid; page-break-inside: avoid; }}

  @media print {{
    /* The page box already carries the margin. Padding here as well was
       costing 1.8in of every 11in page. */
    body {{ padding: 0; max-width: none; }}
    @page {{ margin: 0.5in 0.55in; }}
  }}
</style></head><body>
{photo}{body}
</body></html>
"""


def _photo_html(resume: Resume) -> str:
    """The photo inlined, so the page stays one file however it is served."""
    path = resume.photo_path
    if path is None:
        return ""
    data = base64.b64encode(path.read_bytes()).decode("ascii")
    return (
        f'<img class="photo" alt="" '
        f'src="data:{PHOTO_TYPES[path.suffix.lower()]};base64,{data}">\n'
    )


def render_html(
    resume: Resume, tailored, job_title: str = "", language: str = "en"
) -> str:
    """Very small Markdown subset -> HTML. Print this to get a PDF."""
    md = render_markdown(resume, tailored, language)
    out: list[str] = []
    in_list = False

    def close_list():
        nonlocal in_list
        if in_list:
            out.append("</ul>")
            in_list = False

    for i, line in enumerate(md.splitlines()):
        stripped = line.strip()
        if not stripped:
            close_list()
            continue
        if stripped.startswith("- "):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{_inline(stripped[2:])}</li>")
            continue
        close_list()
        if stripped.startswith("### "):
            out.append(f"<h3>{_inline(stripped[4:])}</h3>")
        elif stripped.startswith("## "):
            out.append(f"<h2>{_inline(stripped[3:])}</h2>")
        elif stripped.startswith("# "):
            out.append(f"<h1>{_inline(stripped[2:])}</h1>")
        elif i < 4 and "·" in stripped:
            out.append(f'<p class="contact">{_inline(stripped)}</p>')
        else:
            out.append(f"<p>{_inline(stripped)}</p>")
    close_list()

    return HTML_SHELL.format(
        name=_escape(resume.name), role=_escape(job_title),
        lang=language, photo=_photo_html(resume), body="\n".join(out),
    )


def _escape(text: str) -> str:
    return (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )


def _inline(text: str) -> str:
    """Escape, then apply **bold** and *italic*."""
    out = _escape(text)
    out = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", out)
    out = re.sub(r"(?<!\*)\*([^*]+?)\*(?!\*)", r"<em>\1</em>", out)
    return out


# --- cover letter ---------------------------------------------------------
#
# Application forms take a PDF. A Markdown file is rejected outright by most
# ATS upload fields, so the letter needs the same treatment as the resume:
# rendered to something an employer can actually open.

MONTHS = {
    "en": ["January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December"],
    "de": ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli",
           "August", "September", "Oktober", "November", "Dezember"],
}

SUBJECT = {
    "en": "Application for {title}",
    "de": "Bewerbung als {title}",
}

LETTER_SHELL = """<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8">
<title>{name} — {subject}</title>
<style>
  body {{ max-width: 7.5in; margin: 0 auto; padding: 0.8in 0.7in;
         font: 10.5pt/1.5 Arial, "Liberation Sans", Helvetica, sans-serif; color: #111; }}
  .sender {{ margin-bottom: 30px; }}
  .sender b {{ color: #2B5B8A; font-size: 13pt; }}
  .to {{ margin-bottom: 10px; }}
  .date {{ text-align: right; margin-bottom: 18px; }}
  .subject {{ font-weight: bold; margin-bottom: 16px; }}
  p {{ margin: 0 0 11px; }}
  ul {{ margin: 0 0 11px; padding-left: 1.6em; }}
  li {{ margin: 0 0 2px; padding-left: 0.3em; }}
  strong {{ font-weight: bold; }}
  @media print {{ body {{ padding: 0; }} @page {{ margin: 0.7in 0.8in; }} }}
</style></head><body>
<div class="sender"><b>{name}</b>{contact}</div>
{recipient}<div class="date">{date}</div>
<div class="subject">{subject}</div>
{body}
</body></html>
"""


def letter_date(language: str = "en", city: str = "", today=None) -> str:
    """Today's date as a letter carries it.

    German letters conventionally lead with the place of writing; English
    ones do not.
    """
    import datetime

    day = today or datetime.date.today()
    month = MONTHS.get(language, MONTHS["en"])[day.month - 1]
    if language == "de":
        stamp = f"{day.day}. {month} {day.year}"
        return f"{city}, {stamp}" if city else stamp
    return f"{day.day} {month} {day.year}"


def render_cover_html(
    resume: Resume, text: str, company: str = "", job_title: str = "",
    language: str = "en", today=None,
) -> str:
    """Lay the cover letter out as a letter.

    The body is emitted verbatim — the salutation and sign-off come from the
    model, so nothing is added around it that could end up duplicated.
    """
    basics = resume.basics
    location = basics.get("location") or {}
    city = location.get("city", "")

    # One line each, as a letterhead stacks them. The street and postcode
    # are optional in the master; without them the city stands alone.
    place = " ".join(b for b in (location.get("postalCode", ""), city) if b)
    lines = [location.get("address", ""), place, basics.get("email"), basics.get("phone")]
    contact = "".join(f"<br>{_escape(b)}" for b in lines if b)

    to = stated_company(company)
    return LETTER_SHELL.format(
        lang=language,
        name=_escape(resume.name),
        contact=contact,
        # No line at all beats a letter addressed to "unknown".
        recipient=f'<div class="to">{_escape(to)}</div>\n' if to else "",
        date=_escape(letter_date(language, city, today)),
        subject=_escape(
            SUBJECT.get(language, SUBJECT["en"]).format(title=job_title)
        ),
        body=letter_body_html(text),
    )


_BULLET = re.compile(r"^\s*[-*•]\s+")


def letter_body_html(text: str) -> str:
    """The model's Markdown letter as HTML: paragraphs, bullet lists, bold.

    A blank line ends a paragraph; a single newline stays inside it, so a
    sign-off and the name under it remain one block. Consecutive bullet
    lines become one list, and a list may follow its lead-in line with no
    blank line between them.
    """
    out: list[str] = []
    for block in (text or "").split("\n\n"):
        para: list[str] = []
        items: list[str] = []

        def flush_para():
            if para:
                out.append(f"<p>{'<br>'.join(para)}</p>")
                para.clear()

        def flush_items():
            if items:
                out.append("<ul>" + "".join(f"<li>{i}</li>" for i in items) + "</ul>")
                items.clear()

        for line in block.strip().split("\n"):
            if not line.strip():
                continue
            if _BULLET.match(line):
                flush_para()
                items.append(_inline(_BULLET.sub("", line, count=1).strip()))
            else:
                flush_items()
                para.append(_inline(line.strip()))
        flush_para()
        flush_items()
    return "\n".join(out)


# --- LaTeX -----------------------------------------------------------------
#
# The resume ships as LaTeX and is compiled with pdflatex. The HTML render
# above stays: it is what `write_outputs` falls back to on a machine with no
# TeX installed, and it is what the dashboard links to for a quick read.
#
# The layout reproduces the candidate's own FlowCV resume: Open Sans in black,
# a headshot top right, contact details behind icons, and sections under a
# solid black rule, with no summary and no footer.

# Every character that would otherwise be a compile error, and the en dash
# role_dates() produces.
_LATEX_ESCAPES = str.maketrans({
    "\\": r"\textbackslash{}",
    "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#",
    "_": r"\_", "{": r"\{", "}": r"\}",
    "~": r"\textasciitilde{}", "^": r"\textasciicircum{}",
    # An en dash is valid UTF-8 source under inputenc, but LaTeX's own
    # spelling is what the rest of the template uses.
    "–": "--",
    # Not in T1 and not mapped by inputenc: a compile error if left bare.
    "→": r"$\rightarrow$", "≈": r"$\approx$",
})


def latex_escape(text: str) -> str:
    """Make arbitrary resume text safe to drop into a .tex file.

    Everything the model writes passes through here. A stray `C#`, `100%` or
    `snake_case` in a bullet is otherwise a compile error, and a resume that
    does not compile is a resume that does not get sent.

    One pass over the input, never over its own output: several of these
    replacements contain braces, and a second pass would escape those too —
    turning `\\textbackslash{}` into `\\textbackslash\\{\\}`.
    """
    return str(text or "").translate(_LATEX_ESCAPES)


_LATEX_PREAMBLE = r"""%-------------------------
% Generated by jobpipe -- do not edit by hand.
% Edit resume.json (the master) or the renderer in src/jobpipe/resume.py.
%-------------------------
\documentclass[a4paper,10pt]{article}

\usepackage[a4paper,left=12mm,right=12mm,top=@TOP@,bottom=@BOTTOM@]{geometry}
\usepackage[utf8]{inputenc}
\usepackage[T1]{fontenc}
\usepackage{textcomp}
\usepackage[default]{opensans}
\usepackage[@BABEL@]{babel}
\usepackage{xcolor}
\usepackage{titlesec}
\usepackage{enumitem}
\usepackage{needspace}
\usepackage{array}
\usepackage{graphicx}
\usepackage{tikz}
\usepackage{fontawesome5}
\usepackage{accsupp}
\usepackage[hidelinks]{hyperref}
\input{glyphtounicode}

\pagestyle{empty}
\urlstyle{same}
\raggedbottom
\raggedright
\setlength{\parindent}{0pt}
\setlength{\tabcolsep}{0pt}

% Keep the generated PDF machine-readable, so an ATS parses it.
\pdfgentounicode=1

% f-ligatures are extracted by many CV parsers as "workow", "verication",
% "eciency". Disabling them guarantees clean text extraction.
\usepackage[expansion=false,protrusion=false,tracking=true]{microtype}
\DisableLigatures[f]{encoding = *, family = *}

\titleformat{\section}{\needspace{5\baselineskip}\fontsize{12pt}{15pt}\selectfont\bfseries}{}{0em}{\textls[30]}%
  [\vspace{1pt}{\titlerule[0.8pt]}]
\titlespacing*{\section}{0pt}{@SECBEFORE@}{@SECAFTER@}

\setlist[itemize]{leftmargin=9pt, labelsep=4pt, topsep=@TOPSEP@, itemsep=@ITEMSEP@,
  parsep=0pt, partopsep=0pt, label={\raisebox{-0.8pt}{\fontsize{14pt}{10pt}\selectfont\textbullet}}}

%-------------------------
% Custom commands
% An entry heading: title and dates on one line, subtitle and place below.
% Never strand a heading at the foot of a page, apart from what it heads.
\newcommand{\resumeEntry}[4]{%
  \needspace{4\baselineskip}%
  \textbf{#1}\hfill #2\par\nopagebreak
  \ifx\relax#3\relax\else\textit{#3}\hfill #4\par\nopagebreak\fi
}
\newcommand{\resumeEntryGap}{\vspace{@ENTRYGAP@}}
\newcommand{\resumeGroupGap}{\vspace{@GROUPGAP@}}
% The icon carries no text of its own: a parser reading the PDF would
% otherwise pick up its glyph as a stray character before each detail.
\newcommand{\contactItem}[2]{\mbox{\makebox[15.5pt][l]{\BeginAccSupp{method=plain,ActualText={ }}\fontsize{9pt}{9pt}\selectfont #1\EndAccSupp{}}#2}\hskip 14pt\relax}
\newsavebox{\resumeKeepBox}

%%%%%%  RESUME STARTS HERE  %%%%%%
\begin{document}
\fontsize{@BODY@}{@LEADING@}\selectfont
"""

# Spacing presets, loosest first. Level 0 is the FlowCV resume's own spacing;
# each later level tightens line, bullet and section spacing a little, so a
# resume that would spill onto a third page is rebuilt one notch tighter
# instead.
DENSITY = [
    {"BODY": "10pt", "LEADING": "12.75pt", "ITEMSEP": "0pt", "TOPSEP": "0pt",
     "SECBEFORE": "15pt", "SECAFTER": "6pt", "ENTRYGAP": "6pt", "GROUPGAP": "4pt",
     "ROWGAP": "8pt", "TOP": "14mm", "BOTTOM": "12mm"},
    {"BODY": "10pt", "LEADING": "12.2pt", "ITEMSEP": "0pt", "TOPSEP": "0pt",
     "SECBEFORE": "12pt", "SECAFTER": "5pt", "ENTRYGAP": "5pt", "GROUPGAP": "3pt",
     "ROWGAP": "6pt", "TOP": "13mm", "BOTTOM": "10mm"},
    {"BODY": "9.5pt", "LEADING": "11.7pt", "ITEMSEP": "0pt", "TOPSEP": "0pt",
     "SECBEFORE": "10pt", "SECAFTER": "4pt", "ENTRYGAP": "4pt", "GROUPGAP": "2.5pt",
     "ROWGAP": "5pt", "TOP": "12mm", "BOTTOM": "10mm"},
    {"BODY": "9pt", "LEADING": "11pt", "ITEMSEP": "0pt", "TOPSEP": "0pt",
     "SECBEFORE": "8pt", "SECAFTER": "3.5pt", "ENTRYGAP": "3.5pt", "GROUPGAP": "2pt",
     "ROWGAP": "4pt", "TOP": "12mm", "BOTTOM": "10mm"},
]


# babel's language name, not the config's two-letter code.
_BABEL = {"en": "english", "de": "ngerman"}

def _display_url(url: str) -> str:
    """The scheme-free form a resume shows: github.com/x, not https://github.com/x/.

    "https://" and "www." are redundant on a printed resume, and a generic
    label like "LinkedIn" tells an ATS nothing: a PDF text extractor reads
    the glyph stream, not the `\\href` target. The domain and path are the
    only part worth showing — self-describing, and the one piece of
    information a recruiter or parser can actually use.
    """
    shown = re.sub(r"^https?://", "", url.strip()).rstrip("/")
    return re.sub(r"^www\.", "", shown)


# Each network's icon; anything else gets a plain link symbol.
_PROFILE_ICONS = {
    "linkedin": r"\faLinkedin", "xing": r"\faXing", "github": r"\faGithub",
    "website": r"\faGlobe",
}

# Side of the square headshot and the gap to its left, as FlowCV sets them.
_PHOTO_SIZE = "97.5pt"
_PHOTO_GAP = "14pt"


def _profile_link(profile: dict) -> str:
    """The profile URL behind its network's icon, linked."""
    url = profile["url"]
    icon = _PROFILE_ICONS.get(profile["network"].lower(), r"\faLink")
    shown = latex_escape(_display_url(url))
    return f"\\contactItem{{{icon}}}{{\\href{{{latex_escape(url)}}}{{{shown}}}}}"


def _latex_header(resume: Resume) -> list[str]:
    """Name and contact details on the left, the headshot on the right."""
    b = resume.basics
    contact = []
    if b.get("email"):
        email = latex_escape(b["email"])
        contact.append(f"\\contactItem{{\\faEnvelope}}{{\\href{{mailto:{email}}}{{{email}}}}}")
    if b.get("phone"):
        contact.append(f"\\contactItem{{\\faPhone}}{{{latex_escape(b['phone'])}}}")
    location = b.get("location") or {}
    where = ", ".join(
        x for x in [
            location.get("address"),
            " ".join(y for y in [location.get("postalCode"), location.get("city")] if y),
            location.get("region"),
        ] if x
    )
    if where:
        contact.append(f"\\contactItem{{\\faMapMarker*}}{{{latex_escape(where)}}}")
    contact += [_profile_link(link) for link in contact_links(b)]

    left = [
        r"\raggedright",
        r"{\fontsize{21pt}{26pt}\selectfont\bfseries\textls[15]{"
        f"{latex_escape(b.get('name', ''))}}}}}\\par\\vspace{{5pt}}",
    ]
    if contact:
        left.append(
            "{\\fontsize{10pt}{21.6pt}\\selectfont " + "\n".join(contact) + "\\par}"
        )

    lines = [r"%----------HEADING----------"]
    photo = resume.photo_file
    if not photo:
        return lines + left + [""]
    return lines + [
        # Pulls the header up to the top margin; the first line of the page
        # would otherwise add its own skip above the photo.
        r"\vspace*{-21pt}",
        f"\\begin{{minipage}}[t]{{\\dimexpr\\textwidth-{_PHOTO_SIZE}-{_PHOTO_GAP}\\relax}}",
        r"\vspace{0pt}",
        *left,
        r"\end{minipage}\hfill%",
        f"\\begin{{minipage}}[t]{{{_PHOTO_SIZE}}}",
        r"\vspace{0pt}",
        r"\begin{tikzpicture}",
        f"\\clip[rounded corners=6pt] (0,0) rectangle ({_PHOTO_SIZE},{_PHOTO_SIZE});",
        f"\\node[anchor=south west,inner sep=0] at (0,0) "
        f"{{\\includegraphics[width={_PHOTO_SIZE}]{{{photo}}}}};",
        r"\end{tikzpicture}",
        r"\end{minipage}\par",
        "",
    ]


def _latex_skills(resume: Resume, tailored, heading: str, row_gap: str) -> list[str]:
    """Skills, kept in the master's groups but filtered to the selection.

    The tailoring returns one flat, relevance-ordered list. Printing it flat
    loses the grouping that makes a long skills section readable, so the
    selection is mapped back onto the master's own groups; a group with
    nothing selected is dropped entirely.

    The section is set as one box and never splits across a page: what does
    not fit moves whole to the next page.
    """
    selected = list(tailored.selected_skills or [])
    if not selected:
        return []

    wanted = {s.strip().lower() for s in selected}
    rows = []
    covered = set()
    for group in resume.skills:
        keywords = [
            k for k in (group.get("keywords") or [])
            if str(k).strip().lower() in wanted
        ]
        if not keywords:
            continue
        covered.update(str(k).strip().lower() for k in keywords)
        rows.append((group.get("name", ""), keywords))

    # Anything the model selected that no master group claims. A group's own
    # name counts as one of its keywords for verification, so the model may
    # return "Automotive" as a skill; that is already the row label and
    # printing it again just adds a row of headings.
    group_names = {(g.get("name") or "").strip().lower() for g in resume.skills}
    leftover = [
        s for s in selected
        if s.strip().lower() not in covered and s.strip().lower() not in group_names
    ]
    if leftover:
        rows.append(("", leftover))

    lines = [
        r"\begin{lrbox}{\resumeKeepBox}\begin{minipage}{\textwidth}\raggedright",
    ]
    for n, (name, keywords) in enumerate(rows):
        if n:
            lines.append(f"\\vspace{{{row_gap}}}")
        if name:
            lines.append(f"\\textbf{{{latex_escape(name)}}}\\par")
        lines.append(" • ".join(latex_escape(str(k)) for k in keywords) + r"\par")
    lines += [
        r"\end{minipage}\end{lrbox}",
        r"\needspace{\dimexpr\ht\resumeKeepBox+\dp\resumeKeepBox+40pt\relax}",
        f"\\section{{{latex_escape(heading)}}}",
        r"\usebox{\resumeKeepBox}\par",
        "",
    ]
    return lines


def _latex_grid(cells: list[str], columns: int, gap: float, row_gap: str) -> list[str]:
    """Cells left to right in equal columns, as Languages and Interests are set."""
    width = (1 - gap * (columns - 1)) / columns
    spec = f"@{{\\hspace{{{gap:.3f}\\textwidth}}}}".join(
        [f">{{\\raggedright\\arraybackslash}}p{{{width:.3f}\\textwidth}}"] * columns
    )
    lines = [f"\\begin{{tabular}}{{@{{}}{spec}@{{}}}}"]
    for start in range(0, len(cells), columns):
        row = cells[start:start + columns]
        row += [""] * (columns - len(row))
        lines.append("  " + " & ".join(row) + f" \\\\[{row_gap}]")
    lines.append(r"\end{tabular}")
    return lines


def _project_date(project: dict, language: str) -> str:
    """The year (or month) a project heading carries on its right."""
    start = format_month(str(project.get("startDate") or ""), language)
    end = format_month(str(project.get("endDate") or ""), language)
    if start and end and start != end:
        return f"{start} -- {end}"
    return end or start


# "Thesis: …", "Recognition: …" — a short label worth setting in bold.
_LABEL = re.compile(r"^([^:.]{1,30}):\s+")


def _labelled(text: str) -> str:
    """Escape a line, setting a leading "Label:" in bold."""
    match = _LABEL.match(text or "")
    if not match:
        return latex_escape(text)
    return (
        f"\\textbf{{{latex_escape(match.group(1))}:}} "
        f"{latex_escape(text[match.end():])}"
    )


def _latex_bullets(items: list[str]) -> list[str]:
    return [
        r"\begin{itemize}",
        *[f"  \\item {latex_escape(item)}" for item in items],
        r"\end{itemize}",
    ]


def render_latex(
    resume: Resume,
    tailored,
    job_title: str = "",
    language: str = "en",
    density: int = 0,
) -> str:
    """Render a tailored resume to a standalone LaTeX document.

    Like `render_markdown`, only the bullets the tailoring selected are
    emitted; education and languages are copied from the master. Sections
    come in SECTION_ORDER.
    """
    h = headings(language)
    preamble = (
        _LATEX_PREAMBLE
        .replace("@BABEL@", _BABEL.get(language, _BABEL["en"]))
    )
    preset = DENSITY[max(0, min(density, len(DENSITY) - 1))]
    for key, value in preset.items():
        preamble = preamble.replace(f"@{key}@", value)
    out = [preamble]
    header = _latex_header(resume)
    parts: dict[str, list[str]] = {name: [] for name in SECTION_ORDER}

    summary = resume_summary(resume, tailored)
    if summary:
        parts["summary"] += [
            f"\\section{{{latex_escape(h['summary'])}}}",
            f"{latex_escape(summary)}\\par",
            "",
        ]

    lines = parts["experience"]
    selected = {r.role_index: r for r in tailored.roles}
    chosen_roles = [
        (role, selected[role.index]) for role in resume.roles
        if role.index in selected and selected[role.index].bullets
    ]
    if chosen_roles:
        lines.append(f"\\section{{{latex_escape(h['experience'])}}}")
        for n, (role, chosen) in enumerate(chosen_roles):
            if n:
                lines.append(r"\resumeEntryGap")
            lines += [
                f"\\resumeEntry{{{latex_escape(role.name)}}}"
                f"{{{latex_escape(role_dates(role, language))}}}"
                f"{{{latex_escape(role.position)}}}"
                f"{{{latex_escape(role.location)}}}",
            ]
            groups = role_bullet_groups(role, chosen.bullets)
            for g, (name, bullets) in enumerate(groups):
                if g:
                    lines.append(r"\resumeGroupGap")
                if name:
                    lines.append(f"\\textit{{{latex_escape(name)}}}\\par\\nopagebreak")
                lines += _latex_bullets([bullet.text for bullet in bullets])
            lines.append("")

    lines = parts["education"]
    if resume.education:
        lines.append(f"\\section{{{latex_escape(h['education'])}}}")
        for n, edu in enumerate(resume.education):
            if n:
                lines.append(r"\resumeEntryGap")
            degree = " ".join(
                x for x in [edu.get("studyType"), edu.get("area")] if x
            )
            dates = " -- ".join(
                format_month(x, language)
                for x in [edu.get("startDate"), edu.get("endDate")] if x
            )
            lines.append(
                f"\\resumeEntry{{{latex_escape(degree)}}}{{{latex_escape(dates)}}}"
                f"{{{latex_escape(edu.get('institution', ''))}}}"
                f"{{{latex_escape(edu.get('location', ''))}}}"
            )
            # The thesis lives in the education summary. On a perception or
            # ADAS posting it is often the most relevant line on the page.
            if edu.get("summary"):
                lines.append(f"{_labelled(edu['summary'])}\\par")
            if edu.get("highlights"):
                lines += _latex_bullets(edu["highlights"])
            lines.append("")

    parts["skills"] += _latex_skills(resume, tailored, h["skills"], preset["ROWGAP"])

    spoken = [
        f"\\textbf{{{latex_escape(item['language'])}}}\\newline "
        f"{latex_escape(item.get('fluency', ''))}"
        for item in resume.languages
        if item.get("language")
    ]
    if spoken:
        parts["languages"] += [
            f"\\section{{{latex_escape(h['languages'])}}}",
            *_latex_grid(spoken, 2, 0.04, "0pt"),
            "",
        ]

    lines = parts["projects"]
    entries = resolve_projects(resume, tailored)
    if entries:
        lines.append(f"\\section{{{latex_escape(h['projects'])}}}")
        for n, (project, bullets) in enumerate(entries):
            if n:
                lines.append(r"\resumeEntryGap")
            lines.append(r"\needspace{5\baselineskip}")
            lines.append(
                f"\\textbf{{{latex_escape(project.get('name', ''))}}}"
                f"\\hfill {latex_escape(_project_date(project, language))}"
                r"\par\nopagebreak"
            )
            subtitle = []
            blurb = project_blurb(project.get("description", ""))
            if blurb:
                subtitle.append(latex_escape(blurb))
            url = (project.get("url") or "").strip()
            if url:
                subtitle.append(
                    f"\\href{{{latex_escape(url)}}}"
                    f"{{{latex_escape(_display_url(url))}}}"
                )
            if subtitle:
                lines.append(
                    "{\\itshape " + " $\\cdot$ ".join(subtitle) + "}\\par\\nopagebreak"
                )
            # The tech stack, straight from the master: what the project was
            # built with, set apart so a skim picks it up.
            stack = [str(k) for k in project.get("keywords") or [] if k]
            if stack:
                lines.append(
                    "{\\itshape "
                    f"{latex_escape(', '.join(stack))}}}\\par\\nopagebreak"
                )
            if len(bullets) == 1:
                lines.append(f"{latex_escape(bullets[0])}\\par")
            else:
                lines += _latex_bullets(bullets)
            lines.append("")

    interests = resume_interests(resume)
    if interests:
        cells = [
            "\\hangindent=9pt\\hangafter=1\\makebox[9pt][l]{\\raisebox{-0.8pt}{\\fontsize{14pt}{10pt}\\selectfont\\textbullet}}"
            + latex_escape(name)
            for name in interests
        ]
        parts["interests"] += [
            f"\\section{{{latex_escape(h['interests'])}}}",
            *_latex_grid(cells, 3, 0.035, "4pt"),
            "",
        ]

    body = [line for name in SECTION_ORDER for line in parts[name]]
    out.append("\n".join(header + body))
    out.append("\n\\end{document}\n")
    return "\n".join(out)


def resume_interests(resume: Resume) -> list[str]:
    """JSON Resume `interests`, as plain names."""
    names = []
    for item in resume.raw.get("interests") or []:
        name = item.get("name") if isinstance(item, dict) else item
        if name:
            names.append(str(name))
    return names
