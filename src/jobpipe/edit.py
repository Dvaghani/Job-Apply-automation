"""Editing a tailored resume by hand.

What is edited is the saved tailoring the documents are built from: the
summary, the skills, and the bullets under each job and project. Names, dates,
links and education come from the profile and are changed there, so that they
stay the same on every resume. Saving rebuilds the documents; no model is asked.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from . import skills as skills_mod
from . import tailor
from .models import clean_text
from .resume import load, project_facts, resume_summary, role_dates

MAX_TEXT = 2000
MAX_BULLETS = 40


class EditError(ValueError):
    """The edit cannot be saved, in words fit for the page."""


class _Bullet(BaseModel):
    source: int = tailor.OWN_BULLET
    text: str = Field(max_length=MAX_TEXT)


class _Entry(BaseModel):
    index: int = Field(ge=0)
    bullets: list[_Bullet] = Field(max_length=MAX_BULLETS)


class _Form(BaseModel):
    language: str
    summary: str = Field(default="", max_length=MAX_TEXT)
    skills: list[str] = Field(max_length=400)
    roles: list[_Entry] = Field(max_length=100)
    projects: list[_Entry] = Field(max_length=100)


def _line(text: str) -> str:
    return " ".join(clean_text(text).split())


def _state(row, language: str) -> tailor.Tailoring:
    states = {lang: t for t, lang in tailor.load_states(Path(row["output_dir"] or ""))} \
        if row["output_dir"] else {}
    if language not in states:
        raise EditError("there is no tailored resume in this language yet. Press Tailor first")
    return states[language]


def to_form(config, row, tailoring: tailor.Tailoring, language: str) -> dict:
    """The resume as the page shows it, in the order it is printed."""
    master = load(config.resume_for(language))
    directory = Path(row["output_dir"])
    if not tailor.state_fits_master(directory, language, master):
        raise EditError(tailor.STALE)
    extra = tailor.saved_extra_skills(directory, language)
    resume = skills_mod.with_skills(master, extra, language)
    tailor.complete_from_master(resume, tailoring)

    def bullets(entry) -> list[dict]:
        return [{"source": b.source_index, "text": b.text} for b in entry.bullets] if entry else []

    roles = {r.role_index: r for r in tailoring.roles}
    chosen = {p.project_index: p for p in tailoring.projects}
    # Printed ones first, in their order; the rest can still be filled again.
    order = [i for i in chosen if i < len(resume.projects)]
    order += [i for i in range(len(resume.projects)) if i not in chosen]

    on = {str(s).strip().lower() for s in tailoring.selected_skills}
    groups = [
        {"name": g.get("name") or "", "skills": [
            {"name": str(k), "on": str(k).strip().lower() in on} for k in g.get("keywords") or []]}
        for g in resume.skills
    ]
    known = {s["name"].strip().lower() for g in groups for s in g["skills"]}
    other = [s for s in tailoring.selected_skills if s.strip().lower() not in known]
    if other:
        groups.append({"name": "", "skills": [{"name": s, "on": True} for s in other]})

    return {
        "summary": resume_summary(resume, tailoring),
        "skills": groups,
        "roles": [
            {"index": r.index, "title": r.position, "where": r.name,
             "dates": role_dates(r, language), "bullets": bullets(roles.get(r.index))}
            for r in resume.roles
        ],
        "projects": [
            {"index": i, "title": resume.projects[i].get("name") or "", "where": "",
             "dates": project_facts(resume.projects[i], language)[0],
             "bullets": bullets(chosen.get(i))}
            for i in order
        ],
    }


def save(config, row, body: dict) -> tuple[list[str], list]:
    """Rebuild the resume from the page. Returns (skills that are not in the
    profile, what verification found)."""
    try:
        form = _Form.model_validate(body)
    except ValidationError as exc:
        raise EditError(
            f"a text is too long (at most {MAX_TEXT} characters) or something is missing"
        ) from exc
    before = _state(row, form.language)
    master = load(config.resume_for(form.language))
    entries = [(form.roles, [len(r.highlights) for r in master.roles]),
               (form.projects, [len(p.get("highlights") or []) for p in master.projects])]
    for section, sizes in entries:
        seen = set()
        for entry in section:
            if entry.index >= len(sizes) or entry.index in seen:
                raise EditError(tailor.STALE)
            seen.add(entry.index)
            if any(b.source >= sizes[entry.index] for b in entry.bullets):
                raise EditError(tailor.STALE)

    def kept(entry: _Entry) -> list[tailor.TailoredBullet]:
        return [
            tailor.TailoredBullet(source_index=max(b.source, tailor.OWN_BULLET), text=_line(b.text))
            for b in entry.bullets if _line(b.text)
        ]

    roles = [tailor.TailoredRole(role_index=e.index, bullets=kept(e)) for e in form.roles]
    projects = [tailor.TailoredProject(project_index=e.index, bullets=kept(e)) for e in form.projects]
    if not any(r.bullets for r in roles):
        raise EditError("keep at least one line under your work experience")

    # What the resume printed before without being in the profile was the
    # tailoring's wording, not a skill added here.
    old = {s.casefold() for s in before.selected_skills}
    added_before = {
        s.casefold() for s in tailor.saved_extra_skills(Path(row["output_dir"]), form.language)}
    chosen = list(dict.fromkeys(filter(None, map(_line, form.skills))))
    added = skills_mod.clean([
        s for s in skills_mod.not_listed(master, chosen)
        if s.casefold() in added_before or s.casefold() not in old
    ])
    edited = tailor.EditedTailoring(**{
        **before.model_dump(exclude={"edited"}),
        "summary": _line(form.summary), "selected_skills": chosen, "selected_projects": [],
        "roles": [r for r in roles if r.bullets], "projects": [p for p in projects if p.bullets],
    })
    return added, tailor.rebuild(config, row, edited, form.language, added)
