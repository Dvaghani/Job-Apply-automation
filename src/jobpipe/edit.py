"""Editing a tailored resume by hand.

What is edited is the saved tailoring the documents are built from: the line
under the name, the summary, the skills, the bullets under each job, and which
projects are printed, in what order, with projects written here as well. Names,
dates and education come from the profile and are changed there, so that they
stay the same on every resume. Saving rebuilds the documents; no model is asked.
"""

from __future__ import annotations

from pathlib import Path

import re

from pydantic import BaseModel, Field, ValidationError

from . import skills as skills_mod
from . import tailor
from .models import clean_text
from .resume import (
    load, project_facts, resolve_projects, resume_headline, resume_summary, role_dates,
)

MAX_TEXT = 2000
MAX_BULLETS = 40
MAX_SHORT = 300
# A link a reader can open: an address with a dot in its host, scheme optional.
_LINK = re.compile(r"^(?:https?://)?[\w-]+(?:\.[\w-]+)+(?:[/?#]\S*)?$", re.I)


class EditError(ValueError):
    """The edit cannot be saved, in words fit for the page."""


class _Bullet(BaseModel):
    source: int = tailor.OWN_BULLET
    text: str = Field(max_length=MAX_TEXT)


class _Entry(BaseModel):
    index: int = Field(ge=0)
    bullets: list[_Bullet] = Field(max_length=MAX_BULLETS)


class _Project(BaseModel):
    # A project from the profile has its index; one written here has a name.
    index: int | None = Field(default=None, ge=0)
    name: str = Field(default="", max_length=MAX_SHORT)
    dates: str = Field(default="", max_length=60)
    link: str = Field(default="", max_length=MAX_SHORT)
    bullets: list[_Bullet] = Field(max_length=MAX_BULLETS)


class _Form(BaseModel):
    language: str
    headline: str = Field(default="", max_length=MAX_SHORT)
    summary: str = Field(default="", max_length=MAX_TEXT)
    skills: list[str] = Field(max_length=400)
    roles: list[_Entry] = Field(max_length=100)
    projects: list[_Project] = Field(max_length=100)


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

    def master_project(i: int, entry=None) -> dict:
        project = resume.projects[i]
        lines = bullets(entry) if entry else [
            {"source": n, "text": str(t)} for n, t in enumerate(project.get("highlights") or [])]
        return {"index": i, "title": project.get("name") or "",
                "dates": project_facts(project, language)[0], "link": "", "own": False,
                "bullets": lines}

    # The projects as printed, in their order, then the profile's others,
    # which can be added back.
    where_is = {id(p): i for i, p in enumerate(resume.projects)}
    printed = []
    for project, texts in resolve_projects(resume, tailoring):
        if project.get("own"):
            printed.append({"index": None, "title": project["name"],
                            "dates": project.get("description") or "",
                            "link": project.get("url") or "", "own": True,
                            "bullets": [{"source": tailor.OWN_BULLET, "text": t} for t in texts]})
        elif id(project) in where_is:
            printed.append(master_project(where_is[id(project)], chosen.get(where_is[id(project)])))
    shown = {p["index"] for p in printed}
    spare = [master_project(i) for i in range(len(resume.projects)) if i not in shown]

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
        "headline": resume_headline(resume, tailoring),
        "profile_headline": str(master.basics.get("label") or "").strip(),
        "summary": resume_summary(resume, tailoring),
        "skills": groups,
        "roles": [
            {"index": r.index, "title": r.position, "where": r.name,
             "dates": role_dates(r, language), "bullets": bullets(roles.get(r.index))}
            for r in resume.roles
        ],
        "projects": printed,
        "spare_projects": spare,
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
    listed = [p for p in form.projects if p.index is not None]
    entries = [(form.roles, [len(r.highlights) for r in master.roles]),
               (listed, [len(p.get("highlights") or []) for p in master.projects])]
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
    projects, own = [], []
    for position, entry in enumerate(form.projects):
        if entry.index is not None:
            projects.append(tailor.TailoredProject(project_index=entry.index, bullets=kept(entry)))
            continue
        name, link = _line(entry.name), _line(entry.link)
        if not name:
            raise EditError("give every project you added a name")
        if link and not _LINK.match(link):
            raise EditError(f"the link of {name} is not a web address")
        own.append(tailor.OwnProject(
            name=name, dates=_line(entry.dates), link=link, position=position,
            bullets=[b.text for b in kept(entry)]))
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
        "roles": [r for r in roles if r.bullets], "projects": projects,
        "own_projects": own, "projects_chosen": True,
        # Following the profile unless changed here.
        "headline": "" if _line(form.headline) == _line(str(master.basics.get("label") or ""))
        else _line(form.headline),
    })
    return added, tailor.rebuild(config, row, edited, form.language, added)
