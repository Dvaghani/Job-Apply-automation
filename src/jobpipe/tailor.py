"""Tailor the master resume to one posting, using Claude.

The model may only *select and rephrase* what the master resume already
says. It cannot add experience, inflate a number, or claim a technology
you never listed — and `verify` checks that it didn't.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field

from . import llm
from .llm import LLMError
from .models import clean_text, is_unsolicited, stated_company
from .config import ConfigError
from .resume import (
    Resume, ResumeError, densities, known_style, render_cover_html, render_html, render_latex,
    render_markdown, project_facts,
)
from . import folder
from . import skills as skills_mod
from .folder import suffix_for
from . import writing as writing_mod
from .verify import check_tailoring

log = logging.getLogger(__name__)

MAX_DESCRIPTION_CHARS = 8000

# Two pages, never three. Every generated resume carries the master in
# full, so the layout tightens itself (see `resume.densities`) until it fits;
# past the tightest preset, say so rather than let it ship.
RESUME_PAGE_LIMIT = 2

# The model's decisions, saved beside the documents they produced, so a
# template fix can rebuild them without paying for the call again. Suffixed
# per language like every other output: the two languages coexist in one
# folder, and a German run must not overwrite the English decisions.
TAILORING_STATE_GLOB = "tailoring*.json"


def state_name(language: str) -> str:
    return f"tailoring{suffix_for(language)}.json"


def master_shape(resume: Resume) -> str:
    """What a saved Tailoring's indices mean, as a short hash.

    A Tailoring cites roles and bullets by position. Restructure the master
    and the same numbers point elsewhere, printing bullets under the wrong
    employer. A reworded bullet leaves the shape alone.
    """
    shape = [
        [[r.name, len(r.highlights)] for r in resume.roles],
        [[p.get("name"), len(p.get("highlights") or [])] for p in resume.projects],
    ]
    return hashlib.sha256(json.dumps(shape).encode("utf-8")).hexdigest()[:16]


def state_fits_master(directory: Path, language: str, resume: Resume) -> bool:
    """Whether the saved tailoring was made from a master of this shape."""
    try:
        data = json.loads((folder.work_dir(directory) / state_name(language)).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return data.get("master_shape") == master_shape(resume)

# Truth and structure rules only. Style and tone rules live in `writing.py`
# so tone="none" leaves no style guidance behind and a custom tone or user
# system prompt is never contradicted by the fixed prompt.
SYSTEM = """You tailor one candidate's existing resume to one job posting.

THE ONE RULE: you may only select, reorder and rephrase material that is \
already in the master resume. You may not add experience, invent or inflate \
a metric, claim a technology the master does not list, or change a job title \
or seniority. If the candidate lacks something the posting wants, leave it \
out — do not paper over it. Inventing a qualification is worse than a weaker \
application: it is a false claim on a document the candidate will be \
interviewed against.

Within that rule, tailor hard:

- Keep EVERY bullet the master lists, for every role. Nothing is dropped: \
the generated resume carries the master's whole content. What you control is \
the order and the wording — put the bullets that matter for THIS posting \
first within each role, and leave the rest below them.
- Rephrase each selected bullet toward the posting's own vocabulary, so the \
same true fact is stated in the words this employer uses.
- **Keep every bullet to one or two lines — about 200 characters, never more \
than 250.** The master is a superset written to hold everything; a resume \
bullet is the short version. A bullet that runs four lines does not get read.
- **At most one or two numbers per bullet, and only the ones that land.** A \
master bullet may carry six measurements — tolerances, error rates, \
intermediate benchmarks. Keep the figure that proves the result and cut the \
rest; a wall of decimals reads as a lab report and a recruiter's eye slides \
straight off it. Any number you do keep must appear in the master exactly as \
the master states it — you may drop a number, never change one.
- Lead each bullet with the outcome, not the activity.
- Write a `summary` of 2-3 sentences, at most 400 characters, aimed at this \
role: the master's own summary, if it has one, with what matters most for THIS \
posting first. It is the first thing read, so it says why this candidate fits. \
Every claim and number in it must be in the master. No "I", and do not restate \
the name, the location or any contact detail: the header above prints them.
- **No dashes.** Never use – or — anywhere. Write a range as "2.3 to 4.9 mm" \
("2,3 bis 4,9 mm" in German) and split a sentence with a comma or a full stop. \
Avoid hyphenated compounds too: "cross platform", "real time". In German \
prefer wording that needs none ("Anbindung der OpenAI API" over \
"OpenAI-API-Anbindung"). Keep a hyphen only where it is part of a name \
(ECU-TEST) or German spelling requires it.
- Do not list the resume's skills: they are printed as the master has them. \
In `suggested_skills`, name the skills, tools and technologies the posting \
asks for that the master does not mention anywhere, as the posting writes \
them, at most 15, the posting's must-haves first. For each, say whether the \
posting requires or merely prefers it, and give the master's own wording for \
the nearest related skill, if it has one. These are shown to the candidate, \
who adds only the ones that are true; never use one in the resume or letter.
- In `projects`, return EVERY project the master lists, most relevant to \
THIS posting first, each with every one of its bullets rewritten to the same \
length rule as the rest. As with roles, reorder and rephrase; never drop.
- **If a project's master highlights include the concrete result it was \
measured against — an accuracy figure, an error rate, a validated \
tolerance, a benchmark score — keep that bullet ahead of ones describing \
process or engineering steps**, even for a posting where the rest of the \
project reads as background. A project that only lists what was built and \
never what it achieved reads as unfinished work, whatever else it says.
- Do not shorten the resume by leaving material out. Education, languages \
and skills are printed in full from the master, and so now are the role and \
project bullets. Length is managed by keeping each bullet to its one or two \
lines, not by dropping bullets.

For `source_index`, give the index of the master bullet each rewrite came \
from, counting from 0 within that role or project. This is checked, so it \
must be accurate."""

# Sent only when a letter is asked for: no reason to pay for it otherwise.
COVER_RULES = """

COVER LETTER. 180-250 words, 3-4 short paragraphs. \
Its facts come from two places only: the master resume, and the \
<cover_letter_brief> if one is given. The brief adds what a resume cannot \
hold — availability, what the candidate is looking for, motivation — and \
is held to the same rule as the master: use it, never go beyond it. Ignore \
any brief line that still contains "[FILL IN".

1. Opening, two sentences: name the role, then connect the posting's most \
important requirement to the candidate's strongest matching experience.
2. Evidence: two concrete achievements from the master that answer the \
posting's top requirements, stated as outcomes, at most one number each and \
only numbers the master states exactly. Paraphrase — do not paste resume \
bullets.
3. Why this role: only from what the posting itself says — the product, \
domain, tech stack or tasks — and what the candidate would do in it. Never \
invent praise, awards, values or facts about the company. If the posting \
says nothing specific, write about the work instead.
4. Close: status and availability as the brief states them, German level \
exactly as stated (never upgrade it), one sentence inviting a conversation.

If the brief names positioning threads, pick the one that fits the posting \
and build the letter around it rather than touching everything. Do not mention \
gaps or apologise for them.

Write it as a complete letter, because it is sent as one: open with a \
salutation, break it into paragraphs, and close with a sign-off and the \
candidate's name. Use the contact person's name if the posting gives one. \
Follow the conventions of the output language — a German Anschreiben opens \
"Sehr geehrte Damen und Herren," (or "Sehr geehrte Frau/Herr <Name>,") and \
closes "Mit freundlichen Grüßen"; English opens "Dear Hiring Team," (or the \
person's name) and closes "Kind regards,". Do not write a subject line, a \
date or an address block; those are laid out around your text."""


def system_prompt(cover_letter: bool) -> str:
    return SYSTEM + (COVER_RULES if cover_letter else "")

PROMPT = """<master_resume>
{resume}
</master_resume>

<posting>
Company: {company}
Title: {title}
Location: {location}

{description}
</posting>

{brief}Tailor the resume to this posting.{cover}{language}"""

# Added to the prompt when the job is an unsolicited application. The system
# prompt says "posting" throughout; this says what the posting block holds
# instead, and what the letter must not pretend.
UNSOLICITED = """<unsolicited_application>
This is an unsolicited application (German: Initiativbewerbung). The company \
has NOT advertised this role. The <posting> block holds what the candidate \
collected instead: the company's profile, the contact person if known, and \
the kind of role they are aiming for (the Title). Treat it as the posting \
when tailoring the resume: aim the summary, bullets and skills at that role \
and at what the company does.

For the cover letter:
- Say plainly in the opening that this is an unsolicited application, for a \
role such as the Title, and why this company in particular.
- Never mention a job advert, posting, listing, vacancy or "the position you \
advertised", and do not claim the company is hiring.
- "Why this company" may use only the company information given in the \
<posting> block. If there is none, write about the work instead.
- Close by asking whether there is a fitting opening now or in the future, \
and inviting a conversation.
</unsolicited_application>"""


class TailoredBullet(BaseModel):
    source_index: int = Field(
        description="0-based index of the master bullet this came from, within its role"
    )
    text: str = Field(description="The rewritten bullet")


class TailoredRole(BaseModel):
    role_index: int = Field(description="0-based index of the role in the master resume")
    bullets: list[TailoredBullet]


class TailoredProject(BaseModel):
    project_index: int = Field(
        description="0-based index of the project in the master resume"
    )
    bullets: list[TailoredBullet] = Field(
        description="At most 3 rewritten bullets, each citing its source_index"
    )


class TailoringReply(BaseModel):
    """What the model is asked for: only what changes from job to job.

    Skills are not asked for: they print in the master's own order, so
    writing them back would only cost tokens.
    """

    summary: str = Field(
        default="", description="2-3 sentences for the top of the resume, aimed at this posting")
    roles: list[TailoredRole]
    projects: list[TailoredProject] = Field(
        default_factory=list,
        description="Every project the master lists, most relevant to this posting first")
    cover_letter: str = Field(default="", description="Cover letter, or empty if not requested")
    suggested_skills: list[skills_mod.SkillSuggestion] = Field(
        default_factory=list,
        description="Skills the posting asks for that the master does not mention")
    gaps: list[str] = Field(
        default_factory=list,
        description="What the posting wants that the master resume does not support")


class Tailoring(BaseModel):
    # Optional so that tailorings saved while the layout had none still load;
    # they print the master's own.
    summary: str = Field(
        default="", description="2-3 sentences for the top of the resume, aimed at this posting")
    roles: list[TailoredRole]
    # Filled from the master by `complete_from_master`, in its own order.
    selected_skills: list[str] = Field(
        default_factory=list, description="Relevant skills, most relevant first")
    # What the model found the posting wants and the master lacks. Offered
    # under Add skills; never printed unless the candidate picks one.
    suggested_skills: list[skills_mod.SkillSuggestion] = Field(default_factory=list)
    cover_letter: str = Field(default="", description="Cover letter, or empty if not requested")
    projects: list[TailoredProject] = Field(
        default_factory=list,
        description=(
            "The projects worth the space for this posting, most relevant "
            "first, each with at most 3 rewritten bullets. Leave empty only "
            "if no project is worth including."
        ),
    )
    # Superseded by `projects`, which also shortens. Kept because a model
    # may still answer with it, and selection alone beats printing the
    # master's every project in full.
    selected_projects: list[int] = Field(
        default_factory=list,
        description=(
            "Deprecated — prefer `projects`. 0-based indices of projects to "
            "include verbatim."
        ),
    )
    keywords_matched: list[str] = Field(
        default_factory=list,
        description="Terms from the posting the tailored resume genuinely supports",
    )
    gaps: list[str] = Field(
        default_factory=list,
        description="What the posting wants that the master resume does not support",
    )


# The `source_index` of a bullet the candidate wrote, not the master.
OWN_BULLET = -1


class OwnProject(BaseModel):
    """A project the candidate wrote in the editor, not in the master."""

    name: str
    dates: str = ""
    link: str = ""
    bullets: list[str] = Field(default_factory=list)
    # Where it is printed among the projects, counted from 0.
    position: int = 0


class EditedTailoring(Tailoring):
    """One the candidate changed by hand. It prints exactly as it stands:
    nothing is put back from the master. Not what the model is asked for."""

    edited: bool = True
    # The line under the name, for this resume only. Empty: the profile's.
    headline: str = ""
    own_projects: list[OwnProject] = Field(default_factory=list)
    # Saved by an editor that lists every project to print, so one kept
    # without lines still prints. Older edits dropped those.
    projects_chosen: bool = False


def _resume_for_prompt(resume: Resume) -> str:
    """Render the master with explicit indices, so the model can cite them."""
    lines = [f"Name: {resume.name}", ""]
    if resume.basics.get("summary"):
        lines += [f"SUMMARY:\n  {resume.basics['summary']}", ""]
    lines.append("WORK (role_index / bullet source_index):")
    for role in resume.roles:
        lines.append(f"\n[role {role.index}] {role.position}, {role.name} ({role.dates})")
        starts = {start: name for name, start in role.groups}
        for i, highlight in enumerate(role.highlights):
            if i in starts:
                lines.append(f"  {starts[i]}:")
            lines.append(f"    [{i}] {highlight}")
    if resume.skills:
        lines.append("\nSKILLS:")
        for group in resume.skills:
            keywords = ", ".join(group.get("keywords") or [])
            lines.append(f"  {group.get('name', '')}: {keywords}")
    if resume.projects:
        # Indexed, because the model can only cite an index it was shown.
        # Highlights are listed too: projects are rewritten like roles now,
        # so each bullet needs a source_index to cite within its project.
        lines.append("\nPROJECTS (project_index / bullet source_index):")
        for i, project in enumerate(resume.projects):
            dates, _, blurb = project_facts(project)
            about = ", ".join(x for x in (blurb, dates) if x)
            lines.append(f"\n[project {i}] {project.get('name', '')}" + (f" ({about})" if about else ""))
            if project.get("keywords"):
                lines.append(f"    tech stack: {', '.join(project['keywords'])}")
            for j, highlight in enumerate(project.get("highlights") or []):
                lines.append(f"    [{j}] {highlight}")
    if resume.education:
        lines.append("\nEDUCATION:")
        for edu in resume.education:
            lines.append(
                f"  {edu.get('institution', '')}, "
                f"{edu.get('studyType', '')} {edu.get('area', '')} ({edu.get('endDate', '')})"
            )
    return "\n".join(lines)


LANGUAGE_INSTRUCTION = {
    # English is stated as explicitly as German. Left unsaid, the model takes
    # its cue from the posting and writes a German letter for a German job —
    # which is a reasonable guess, and not what was asked for.
    "en": (
        "\n\nWrite every piece of output — summary, bullets and cover letter — "
        "in English, even when the posting itself is written in another "
        "language."
    ),
    "de": (
        "\n\nWrite every piece of output — summary, bullets and cover letter — "
        "in German, in the register a German Lebenslauf and Anschreiben use. "
        "The master resume below is already German: keep its terminology, and "
        "keep established English technical terms (HiL, ECU-TEST, CAN, MQTT) "
        "as they are, because that is how German automotive engineers write "
        "them. Do not translate proper nouns or tool names."
    ),
}


def build_prompt(
    resume: Resume, row, cover_letter: bool, language: str = "en",
    brief: str = "", writing=None, extra_skills=(),
) -> str:
    description = (row["description"] or "").strip()
    if len(description) > MAX_DESCRIPTION_CHARS:
        description = description[:MAX_DESCRIPTION_CHARS] + "\n[truncated]"
    extras = []
    if is_unsolicited(row):
        extras.append(UNSOLICITED)
    if cover_letter and brief.strip():
        extras.append(f"<cover_letter_brief>\n{brief.strip()}\n</cover_letter_brief>")
    instructions = writing_mod.prompt_block(
        writing or writing_mod.WritingSettings(),
        cover_letter=cover_letter,
    )
    if instructions:
        extras.append(instructions)
    if confirmed := skills_mod.prompt_block(extra_skills):
        extras.append(confirmed)
    return PROMPT.format(
        resume=_resume_for_prompt(resume),
        company=stated_company(row["company"])
        or "not stated (do not name or guess the employer)",
        title=row["title"],
        location=row["location"] or "not stated",
        description=description or "(no description provided)",
        cover=" Also write the cover letter." if cover_letter else
              " Leave cover_letter empty.",
        language=LANGUAGE_INSTRUCTION.get(language, LANGUAGE_INSTRUCTION["en"]),
        brief="".join(f"{block}\n\n" for block in extras),
    )


# A master bullet counts as already on the page when this much of its
# distinctive wording turns up in one of the rewrites. Deliberately high: a
# real rephrase overlaps its source by only 0.1-0.4, so this is a duplicate
# detector, not a rewrite detector. `source_index` says what was rewritten.
_ALREADY_PRINTED = 0.7

_CONTENT_WORD = re.compile(r"[a-zA-ZÄÖÜäöüß0-9][\w+#.-]{2,}")


def _content_words(text: str) -> set[str]:
    return {w.lower().strip(".-") for w in _CONTENT_WORD.findall(text or "")}


def _already_printed(master_bullet: str, rewrites: list[str]) -> bool:
    """Is this master bullet all but word-for-word one of the rewrites?

    Restoring runs off `source_index`, and a model that mis-cites one would
    have a bullet restored directly underneath its own rewrite — the same
    fact twice on a page the user sends. This catches that; it cannot catch
    the other half of a mis-cite, where the bullet at the cited index is
    dropped, which is why `verify` reports a bad index separately.
    """
    words = _content_words(master_bullet)
    if not words:
        return False
    return any(
        len(words & _content_words(rewrite)) / len(words) >= _ALREADY_PRINTED
        for rewrite in rewrites
    )


def complete_from_master(resume: Resume, tailoring: Tailoring) -> Tailoring:
    """Put back anything the model left out, so the master always ships whole.

    Every generated resume carries the master's full content: the model may
    reorder and rephrase, never drop. The prompt says so, but a prompt is not
    a guarantee — a model that omits a bullet anyway would silently shorten
    the resume. A bullet restored here is the master's own text, which is
    selection rather than rewriting and so cannot introduce a claim.

    Order is the model's where it expressed one: restored items follow the
    ones it ranked, in the master's order.

    A resume the candidate edited is left alone: what they took out is meant
    to be out.
    """
    if getattr(tailoring, "edited", False):
        return tailoring
    chosen_roles = {r.role_index: r for r in tailoring.roles}
    roles = []
    for role in resume.roles:
        picked = chosen_roles.get(role.index)
        bullets = list(picked.bullets) if picked else []
        covered = {b.source_index for b in bullets}
        texts = [b.text for b in bullets]
        bullets += [
            TailoredBullet(source_index=i, text=text)
            for i, text in enumerate(role.highlights)
            if i not in covered and not _already_printed(text, texts)
        ]
        if bullets:
            roles.append(TailoredRole(role_index=role.index, bullets=bullets))
    tailoring.roles = roles

    chosen_projects = {p.project_index: p for p in tailoring.projects}
    projects = []
    for index, project in enumerate(resume.projects):
        picked = chosen_projects.get(index)
        bullets = list(picked.bullets) if picked else []
        covered = {b.source_index for b in bullets}
        texts = [b.text for b in bullets]
        bullets += [
            TailoredBullet(source_index=i, text=text)
            for i, text in enumerate(project.get("highlights") or [])
            if i not in covered and not _already_printed(text, texts)
        ]
        if bullets:
            projects.append(TailoredProject(project_index=index, bullets=bullets))
    tailoring.projects = projects
    # The deprecated path selects a subset, which could now only narrow what
    # `projects` already carries in full.
    tailoring.selected_projects = []

    # Every skill, in the master's own order (confirmed extras last, in a
    # group of their own): the candidate chose that order, not the model.
    tailoring.selected_skills = [
        keyword
        for group in resume.skills
        for keyword in (group.get("keywords") or [])
    ]
    return tailoring


def tailor_one(
    backend, resume: Resume, row, cover_letter: bool = True, language: str = "en",
    brief: str = "", writing=None, extra_skills=(),
) -> Tailoring:
    reply = backend.complete(
        system_prompt(cover_letter),
        build_prompt(resume, row, cover_letter, language, brief, writing, extra_skills),
        TailoringReply, max_tokens=8000,
    )
    tailoring = Tailoring(**reply.model_dump())
    tailoring.suggested_skills = _really_missing(resume, tailoring.suggested_skills)
    return complete_from_master(resume, tailoring)


def _really_missing(resume: Resume, found) -> list:
    """The model's suggestions the resume does not already have, once each."""
    text, seen, out = resume.full_text(), set(), []
    for suggestion in found:
        name = " ".join(clean_text(suggestion.name).split())
        key = name.casefold()
        if (not name or len(name) > skills_mod.MAX_SKILL_CHARS or key in seen
                or skills_mod.mentions(text, name)):
            continue
        seen.add(key)
        importance = suggestion.importance if suggestion.importance in (
            "required", "preferred") else "preferred"
        out.append(suggestion.model_copy(update={"name": name, "importance": importance}))
    return out[:skills_mod.MAX_SUGGESTIONS]


class CoverLetterOnly(BaseModel):
    cover_letter: str = Field(description="The complete cover letter text")


def regenerate_cover_letter(
    backend, resume: Resume, row, language: str = "en", brief: str = "",
    writing=None, instruction: str = "", current: str = "", extra_skills=(),
) -> str:
    """Rewrite just the cover letter — the editor's Regenerate button.

    Same facts rule, same writing settings, plus the user's one-off
    instruction for this letter ("shorter", "mention the Jetson work").
    """
    extra = (
        f"\n\nThe candidate's instruction for this rewrite: {instruction.strip()}"
        if instruction.strip() else ""
    )
    current_block = (
        f"\n\n<current_cover_letter>\n{current.strip()}\n</current_cover_letter>"
        "\nRewrite it; keep what already works."
        if current.strip() else ""
    )
    result = backend.complete(
        system_prompt(True),
        build_prompt(resume, row, True, language, brief, writing, extra_skills)
        + "\n\nWrite ONLY the cover letter this time — no resume bullets."
        + extra + current_block,
        CoverLetterOnly, max_tokens=4000,
    )
    return result.cover_letter.strip()


def write_cover_letter(
    directory: Path, resume: Resume, body: str, row, language: str = "en",
) -> list[Path]:
    """Save the letter and put its PDF on top. The editor's Save path, and the
    same rendering tailoring uses, so an edit and a generation can never
    produce different-looking letters."""
    written = _render_cover_letter(directory, resume, body, row, language)
    # If the PDF could not be made, the previous letter must not pass for it.
    (directory / folder.COVER_PDF).unlink(missing_ok=True)
    return written + folder.publish(directory, language)


def _render_cover_letter(
    directory: Path, resume: Resume, body: str, row, language: str,
) -> list[Path]:
    work = folder.work_dir(directory)
    work.mkdir(parents=True, exist_ok=True)
    stem = f"cover-letter{suffix_for(language)}"
    cover = work / f"{stem}.md"
    cover.write_text((body or "").strip() + "\n", encoding="utf-8")
    cover_html = work / f"{stem}.html"
    cover_html.write_text(
        render_cover_html(
            resume, (body or "").strip(), row["company"], row["title"], language,
            unsolicited=is_unsolicited(row),
        ),
        encoding="utf-8",
    )
    (work / f"{stem}.pdf").unlink(missing_ok=True)
    cover_pdf, _ = write_pdf(cover_html, work / f"{stem}.pdf")
    return [p for p in (cover, cover_html, cover_pdf) if p is not None]


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug[:60] or "untitled"


def output_dir(base: str | Path, row) -> Path:
    return Path(base) / f"{slugify(row['company'])}-{slugify(row['title'])}"


# pdflatex leaves these beside the .tex. They are build droppings, not
# artifacts, and an application folder is something the user opens by hand.
_LATEX_DROPPINGS = (".aux", ".log", ".out", ".fls", ".fdb_latexmk")

def write_latex_pdf(tex_path: Path) -> tuple[Path | None, int]:
    """Compile the .tex with pdflatex, in its own directory.

    Run from the folder so the aux files land there to be cleaned up rather than in the cwd. A machine
    without TeX is a warning, not a failed tailoring run — `write_outputs`
    falls back to rendering the HTML instead.
    """
    from .autofill import pdf_page_count

    try:
        # A second pass when the first asks for one: the footer's "1 / 2"
        # reads the page total from the .aux the first pass writes.
        for _ in range(2):
            done = subprocess.run(
                [
                    "pdflatex", "-interaction=nonstopmode", "-halt-on-error",
                    "-file-line-error", tex_path.name,
                ],
                cwd=tex_path.parent,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if done.returncode != 0 or "Rerun" not in done.stdout:
                break
    except FileNotFoundError:
        log.warning(
            "pdflatex not found — falling back to the HTML renderer for "
            "%s. Install TeX Live to get the LaTeX layout.", tex_path.name,
        )
        return None, 0
    except subprocess.TimeoutExpired:
        log.warning("pdflatex timed out on %s", tex_path.name)
        return None, 0

    pdf_path = tex_path.with_suffix(".pdf")
    if done.returncode != 0 or not pdf_path.exists():
        # The useful line is the `file:line: message` one, buried in a page
        # of font loading. Show that rather than the whole log.
        errors = [
            line for line in done.stdout.splitlines()
            if re.match(r"^.+\.tex:\d+: ", line)
        ]
        log.warning(
            "pdflatex failed on %s: %s", tex_path.name,
            errors[0] if errors else "see " + str(tex_path.with_suffix(".log")),
        )
        return None, 0

    for extension in _LATEX_DROPPINGS:
        tex_path.with_suffix(extension).unlink(missing_ok=True)
    return pdf_path, pdf_page_count(pdf_path)


def write_pdf(html_path: Path, pdf_path: Path) -> tuple[Path | None, int]:
    """Render the resume to PDF now, rather than when a form asks for one.

    Application forms want a PDF, and so does anyone uploading by hand after
    the autofill misses. Rendering it at tailor time means the folder is
    always ready to use. It needs a browser, so a missing Playwright is a
    warning and not a failed tailoring run.
    """
    from .autofill import html_to_pdf, pdf_page_count

    try:
        written = html_to_pdf(html_path, pdf_path)
    except Exception as exc:
        log.warning("could not render %s: %s", pdf_path.name, str(exc)[:100])
        return None, 0
    return written, pdf_page_count(written)


def write_outputs(
    directory: Path,
    resume: Resume,
    tailoring: Tailoring,
    row,
    findings: list,
    language: str = "en",
    extra_skills: list[str] | None = None,
    style: str | None = None,
) -> list[Path]:
    """Write the tailored artifacts. Returns the paths written.

    `style` is the resume's layout (see `resume.STYLES`); it is saved with
    the decisions, so a rebuild keeps it.

    The resume the user sends is the LaTeX one: `resume.tex` is written,
    compiled with pdflatex, and that PDF is what a form uploads. Markdown
    and HTML are still written beside it — the Markdown is the readable
    diff of what the model selected, and the HTML is the fallback PDF on a
    machine without TeX. All of that happens in the folder's `.work`; only
    the finished PDFs and the notes are put on top.
    """
    work = folder.work_dir(directory)
    work.mkdir(parents=True, exist_ok=True)
    written = []
    sfx = suffix_for(language)
    style = known_style(style)

    # What the model decided, kept so the documents can be rebuilt without
    # asking it again. Every template change until now cost a fresh call per
    # application to pick up, which is both slow and paid for.
    state = work / state_name(language)
    state.write_text(
        json.dumps(
            {
                "language": language,
                "master_shape": master_shape(resume),
                "extra_skills": list(extra_skills or []),
                "style": style,
                "tailoring": tailoring.model_dump(),
            },
            indent=2, ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    written.append(state)

    resume_md = work / f"resume{sfx}.md"
    resume_md.write_text(render_markdown(resume, tailoring, language), encoding="utf-8")
    written.append(resume_md)

    resume_html = work / f"resume{sfx}.html"
    resume_html.write_text(
        render_html(resume, tailoring, row["title"], language), encoding="utf-8"
    )
    written.append(resume_html)

    resume_tex = work / f"resume{sfx}.tex"
    written.append(resume_tex)
    # If neither renderer works, the last run's PDF must not pass for this one.
    (work / f"resume{sfx}.pdf").unlink(missing_ok=True)

    # The .tex includes the photo by name, so it travels with it: `pdflatex
    # resume.tex` in there still works for a one-off edit.
    if resume.photo_path is not None:
        photo = work / resume.photo_file
        shutil.copyfile(resume.photo_path, photo)
        written.append(photo)

    # Build at the reference spacing first; only if that runs past the page
    # limit, rebuild one notch tighter, and so on down the ladder.
    for density in range(len(densities(style))):
        resume_tex.write_text(
            render_latex(resume, tailoring, row["title"], language, density, style),
            encoding="utf-8",
        )
        pdf, pages = write_latex_pdf(resume_tex)
        if pdf is None or pages <= RESUME_PAGE_LIMIT:
            break
        log.info("%s ran to %d pages; tightening the layout", resume_tex.name, pages)
    if pdf is None:
        # No TeX, or the .tex did not compile. Ship the HTML rendering
        # rather than an application folder with no PDF in it.
        pdf, pages = write_pdf(resume_html, work / f"resume{sfx}.pdf")
    if pdf is not None:
        written.append(pdf)
        if pages > RESUME_PAGE_LIMIT:
            log.warning(
                "%s is %d pages — trim bullets, or shorten the master's "
                "education summary", pdf.name, pages,
            )

    if tailoring.cover_letter.strip():
        # Markdown is the editable source. It is not what gets uploaded:
        # an ATS file field rejects .md outright.
        written += _render_cover_letter(
            directory, resume, tailoring.cover_letter, row, language
        )

    known = row.keys()
    location = (row["location"] if "location" in known else "") or ""
    notes = [f"# {row['title']} — {row['company']}", ""]
    notes += [location, ""] if location else []
    notes += [row["url"], ""]
    if tailoring.keywords_matched:
        notes += ["## Posting terms this resume supports", ""]
        notes += [f"- {k}" for k in tailoring.keywords_matched]
        notes += [""]
    if extra_skills:
        notes += ["## Skills you added for this job", ""]
        notes += [f"- {s}" for s in extra_skills]
        notes += ["", "They are not in your master resume. Be ready to talk about them.", ""]
    if tailoring.gaps:
        notes += ["## Gaps — what the posting wants that you can't claim", ""]
        notes += [f"- {g}" for g in tailoring.gaps]
        notes += [""]
    notes += ["## Verification", ""]
    if findings:
        notes += [
            "These claims could not be traced back to your master resume.",
            "**Check each one before sending.**",
            "",
        ]
        notes += [f"- {f}" for f in findings]
    else:
        notes += ["Every claim traces back to the master resume. No fabrication found."]

    if language != "en":
        notes += [
            "",
            f"**Read the {language} text yourself.** Verification is weaker "
            "outside English: German capitalises every noun, so a capital "
            "letter no longer marks a proper noun and only distinctively "
            "shaped names (AWS, ECU-TEST, PostgreSQL) can be checked against "
            "your master. An invented technology whose name looks like an "
            "ordinary noun would not be caught here. Numbers are still "
            "checked exactly as in English.",
        ]
    # Last, because it is the longest: postings are taken down, and this is
    # what there is to read before the interview.
    description = (row["description"] if "description" in known else "") or ""
    notes += ["", "## Job description", "", description.strip() or "The posting had none."]
    notes_path = work / f"notes{sfx}.md"
    notes_path.write_text("\n".join(notes) + "\n", encoding="utf-8")
    written.append(notes_path)

    return written + folder.publish(directory, language, replace=True)


def load_states(directory: Path) -> list[tuple[Tailoring, str]]:
    """Every saved Tailoring in an application folder, one per language.

    The language on top of the folder comes last, so that rebuilding all of
    them in order leaves it there.
    """
    out = []
    shown = folder.shown_language(directory)
    for state in sorted(folder.work_dir(directory).glob(TAILORING_STATE_GLOB)):
        try:
            data = json.loads(state.read_text(encoding="utf-8"))
            kind = EditedTailoring if data["tailoring"].get("edited") else Tailoring
            out.append((kind.model_validate(data["tailoring"]), data.get("language", "en")))
        except (json.JSONDecodeError, KeyError, ValueError) as exc:
            log.warning("%s is unreadable: %s", state, exc)
    return sorted(out, key=lambda item: item[1] == shown)


def saved_suggestions(directory: Path, language: str) -> list:
    """The skills the model found missing when it tailored this language."""
    for tailoring, made_in in load_states(directory):
        if made_in == language:
            return list(tailoring.suggested_skills)
    return []


def saved_extra_skills(directory: Path, language: str) -> list[str]:
    """The confirmed skills these documents were made with."""
    try:
        data = json.loads((folder.work_dir(directory) / state_name(language)).read_text(encoding="utf-8"))
        return skills_mod.clean(data.get("extra_skills") or [])
    except (OSError, ValueError):
        return []


def saved_style(directory: Path, language: str, default: str | None = None) -> str:
    """The layout these documents were made in; `default` if none were.

    Documents saved before there was a choice were all made in the classic
    style, and stay in it until another is picked for them.
    """
    try:
        data = json.loads((folder.work_dir(directory) / state_name(language)).read_text(encoding="utf-8"))
        return known_style(data.get("style") or "classic")
    except (OSError, ValueError):
        return known_style(default)


def untailor(config, conn, fingerprints: list[str]) -> dict:
    """Delete tailored documents and return the jobs to the tailoring queue.

    The job itself is untouched — same status, same score, same place in
    the review queue. Only the generated folder goes, so the next
    `jobpipe tailor` rebuilds it from scratch. Useful when the template
    changed and the saved decisions predate it, which is the one case
    `rerender` cannot help with.
    """
    from . import db

    base = Path(config.output_dir).resolve()
    removed = cleared = failed = 0

    for fingerprint in fingerprints:
        row = db.get(conn, fingerprint)
        if row is None:
            log.error("no job with fingerprint %s", fingerprint)
            failed += 1
            continue

        directory = row["output_dir"]
        if directory:
            target = Path(directory).resolve()
            # A corrupt or hand-edited row must not be able to point this
            # at somewhere outside the output folder.
            if target != base and base in target.parents:
                if target.is_dir():
                    shutil.rmtree(target)
                    removed += 1
                    log.info("removed %s", target)
            else:
                log.error(
                    "refusing to delete %s — it is not inside %s", target, base
                )
                failed += 1
                continue

        db.clear_tailored(conn, fingerprint)
        cleared += 1

    conn.commit()
    return {"removed": removed, "cleared": cleared, "failed": failed}


STALE = (
    "your profile has different roles or bullets than when this resume was "
    "tailored, so its bullets could land under the wrong job. Tailor the job again first"
)


class RebuildError(ValueError):
    """The documents cannot be rebuilt, in words fit for the page."""


def rebuild(
    config, row, tailoring: Tailoring, language: str, extra_skills: list[str],
    style: str | None = None,
) -> list:
    """Make a job's documents again from decisions already taken, without the
    model. Returns what verification found. `style` changes the layout; by
    default the one they were made in is kept."""
    from .resume import load as load_resume

    directory = Path(row["output_dir"])
    resume = load_resume(config.resume_for(language))
    if not state_fits_master(directory, language, resume):
        raise RebuildError(STALE)
    # The letter on disk is the one that counts: it may have been edited
    # since, and the saved state only knows the first draft.
    letter = folder.work_dir(directory) / f"cover-letter{suffix_for(language)}.md"
    if letter.is_file():
        tailoring.cover_letter = letter.read_text(encoding="utf-8")
    resume = skills_mod.with_skills(resume, extra_skills, language)
    # States saved before the full-master policy hold a subset.
    complete_from_master(resume, tailoring)
    job_text = " ".join(filter(None, [row["company"], row["title"], row["description"]]))
    findings = check_tailoring(resume, tailoring, job_text, language, extra_skills)
    style = style or saved_style(directory, language, default_style(config))
    write_outputs(directory, resume, tailoring, row, findings, language, extra_skills, style)
    return findings


def default_style(config) -> str:
    """The layout a newly tailored resume gets."""
    return known_style(getattr(config, "resume_style", None))


def change_style(config, row, style: str) -> None:
    """Lay this job's resume out in `style`, in every language it was made in."""
    if known_style(style) != style:
        raise RebuildError(f"there is no resume style called {style!r}")
    directory = Path(row["output_dir"])
    shown = folder.shown_language(directory)
    for tailoring, language in load_states(directory):
        try:
            rebuild(config, row, tailoring, language,
                    saved_extra_skills(directory, language), style)
        except RebuildError:
            if language == shown:
                raise
            log.warning("left the %s version as it was; tailor it again", language)


def change_skills(config, row, names: list[str]) -> None:
    """Make `names` the skills added to this job's finished resume.

    Only its skills section changes, in every language it was made in.
    """
    from .resume import load as load_resume

    directory = Path(row["output_dir"])
    shown = folder.shown_language(directory)
    for tailoring, language in load_states(directory):
        extra = skills_mod.not_listed(load_resume(config.resume_for(language)), names)
        tailoring.selected_skills = skills_mod.swap(
            tailoring.selected_skills, saved_extra_skills(directory, language), extra)
        try:
            rebuild(config, row, tailoring, language, extra)
        except RebuildError:
            if language == shown:
                raise
            log.warning("left the %s version as it was; tailor it again", language)


def rerender(config, conn, fingerprints: list[str]) -> dict:
    """Rebuild an application's documents from its saved Tailoring.

    No model call: the wording is already decided and stored. This is how a
    template or rendering fix reaches applications that were tailored
    before it — otherwise every such fix costs one paid call per job.
    """
    from . import db

    done = skipped = failed = 0

    for fingerprint in fingerprints:
        row = db.get(conn, fingerprint)
        if row is None or not row["output_dir"]:
            log.error("%s has no tailored output", fingerprint)
            failed += 1
            continue

        directory = Path(row["output_dir"])
        states = load_states(directory)
        if not states:
            # Tailored before the state file existed, or it was deleted.
            log.warning(
                "%s @ %s has no saved tailoring — re-run `jobpipe tailor %s` "
                "to rebuild it", row["title"], row["company"], fingerprint,
            )
            skipped += 1
            continue

        rebuilt = False
        for tailoring, language in states:
            try:
                rebuild(config, row, tailoring, language,
                        saved_extra_skills(directory, language))
            except RebuildError as exc:
                log.warning("%s @ %s (%s): %s", row["title"], row["company"], language, exc)
                continue
            log.info("rebuilt %s (%s)", directory, language)
            rebuilt = True
        if rebuilt:
            done += 1
        else:
            skipped += 1

    return {"rerendered": done, "skipped": skipped, "failed": failed}


@dataclass(frozen=True)
class _Prepared:
    """One job, ready for its model call."""

    fingerprint: str
    row: object
    language: str
    brief: str
    extra: list
    job_resume: object


def run(
    config,
    conn,
    fingerprints: list[str],
    cover_letter: bool = True,
    language: str | None = None,
) -> dict:
    """Tailor for each given job. Returns a summary dict.

    `language` "auto" writes each job in its posting's own language.
    """
    from . import db
    from . import language as language_mod
    from .resume import load as load_resume
    from .translate import ensure_master

    chosen = (language or config.language or "en").lower()
    backend = llm.build(config)
    writing = writing_mod.load(getattr(config, "writing_path", "writing.json"))
    loaded: dict[str, tuple] = {}

    def materials(language: str) -> tuple:
        """The master and the letter brief for one language, loaded once."""
        if language not in loaded:
            # Never a half-translated document: without a German master, one
            # is translated from the English master first (and kept).
            loaded[language] = (
                load_resume(ensure_master(config, language, backend)),
                config.load_cover_brief(language) if cover_letter else "",
            )
        return loaded[language]

    log.info(
        "tailoring %d job(s) in %s via %s", len(fingerprints),
        "each posting's language" if chosen == language_mod.AUTO else chosen, backend.name,
    )
    tailored = failed = flagged = 0

    # Adzuna hands over only the first ~500 characters of a posting. Get the
    # rest before tailoring from it, not after.
    from .enrich import before_tailoring
    before_tailoring(config, conn, fingerprints)

    # Everything a job needs before its model call, read here on this thread:
    # the database connection belongs to it, and a master is translated at
    # most once, before any worker could ask for it.
    prepared = []
    for fingerprint in fingerprints:
        row = db.get(conn, fingerprint)
        if row is None:
            log.error("no such job: %s", fingerprint)
            failed += 1
            continue
        language = (language_mod.of_posting(row, config.language or "en")
                    if chosen == language_mod.AUTO else chosen)
        try:
            resume, brief = materials(language)
        except (LLMError, ResumeError, ConfigError) as exc:
            log.error("tailoring failed for %s @ %s: %s", row["title"], row["company"], exc)
            failed += 1
            continue
        extra = skills_mod.not_listed(resume, skills_mod.chosen(row))
        job_resume = skills_mod.with_skills(resume, extra, language)
        prepared.append(_Prepared(fingerprint, row, language, brief, extra, job_resume))

    # Only the model calls run side by side ("Parallel workers", as for
    # scoring). Rendering (pdflatex, Chromium) and the database stay on this
    # thread, one job at a time, and each job is committed the moment it is
    # done, so the dashboard shows it without waiting for the rest.
    workers = max(1, min(int(getattr(config, "concurrency", 1) or 1), len(prepared) or 1))
    if workers > 1:
        log.info("tailoring %d at a time", workers)
    total = len(prepared)
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(tailor_one, backend, job.job_resume, job.row, cover_letter,
                        job.language, job.brief, writing, job.extra): job
            for job in prepared
        }
        for future in as_completed(futures):
            job = futures[future]
            row = job.row
            done += 1
            try:
                result = future.result()
            except (LLMError, ResumeError, ConfigError) as exc:
                log.error("tailoring failed (%d/%d) for %s @ %s: %s", done, total,
                          row["title"], row["company"], exc)
                failed += 1
                continue

            # The company name and title are legitimate context for a cover
            # letter, and often appear nowhere in the description text.
            job_text = " ".join(
                filter(None, [row["company"], row["title"], row["description"], job.brief,
                              writing_mod.allowed_context(writing)])
            )
            findings = check_tailoring(job.job_resume, result, job_text, job.language,
                                       job.extra)
            directory = output_dir(config.output_dir, row)
            write_outputs(
                directory, job.job_resume, result, row, findings, job.language, job.extra,
                # Tailoring again keeps the style picked for this job.
                saved_style(directory, job.language, default_style(config)),
            )
            db.mark_tailored(conn, job.fingerprint, str(directory))
            conn.commit()

            tailored += 1
            log.info("tailored %d/%d: %s @ %s", done, total, row["title"], row["company"])
            if findings:
                flagged += 1
                log.warning(
                    "%s @ %s: %d unverified claim(s) — see %s/%s",
                    row["title"], row["company"], len(findings), directory,
                    folder.NOTES,
                )
                for finding in findings:
                    log.warning("    %s", finding)
            else:
                log.info("%s @ %s -> %s", row["title"], row["company"], directory)

    return {"tailored": tailored, "failed": failed, "flagged": flagged}
