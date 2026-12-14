"""Config loading: watchlist, hard filters, and your profile."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

DEFAULT_CONFIG_PATH = Path("config.yaml")
DEFAULT_PROFILE_PATH = Path("profile.md")

# Opus is the default because scoring quality is the whole point of this
# stage — a bad score wastes a real application slot. Override `model` in
# config.yaml with claude-sonnet-5 or claude-haiku-4-5 to cut cost.
DEFAULT_MODEL = "claude-opus-5"

# Backend default. "claude-cli" runs on a Claude Pro/Max subscription via the
# Claude Code CLI; "antigravity" runs Gemini on a Google account via the
# Antigravity CLI; "api" needs ANTHROPIC_API_KEY and separate API credits.
DEFAULT_BACKEND = "api"
BACKENDS = ("claude-cli", "antigravity", "api", "gemini")
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
# The CLI takes aliases (opus/sonnet/haiku) rather than full model ids.
DEFAULT_CLI_MODEL = "sonnet"
# `agy models` lists the ids. Reasoning effort is part of the id rather than
# a separate flag, so -high is a model choice, not a setting beside it.
DEFAULT_AGY_MODEL = "gemini-3.8-flash-high"


class ConfigError(RuntimeError):
    pass


@dataclass
class Filters:
    """Cheap, deterministic rules applied before any LLM call.

    Every field is optional; an unset field means "don't filter on this".
    """

    min_salary: int | None = None
    locations: list[str] = field(default_factory=list)
    remote_only: bool = False
    title_include: list[str] = field(default_factory=list)
    title_exclude: list[str] = field(default_factory=list)
    max_age_days: int | None = None


@dataclass
class Config:
    sources: dict = field(default_factory=dict)
    filters: Filters = field(default_factory=Filters)
    model: str = DEFAULT_MODEL
    backend: str = DEFAULT_BACKEND
    cli_model: str = DEFAULT_CLI_MODEL
    cli_timeout: int = 300
    # How many jobs to score at once. Each call is its own subprocess or HTTP
    # request, so the wait overlaps — the CLI backends spend most of a call
    # starting up, and that is the part this hides. Too high and the backend
    # starts refusing on rate limits or quota.
    concurrency: int = 4
    agy_model: str = DEFAULT_AGY_MODEL
    # Roomier than the Claude CLI's: `agy` sends a large system prompt of its
    # own before ours, so even a short call runs to tens of seconds.
    agy_timeout: int = 600
    gemini_model: str = DEFAULT_GEMINI_MODEL
    # Tone / system prompt / stories for generated documents (Settings page).
    writing_path: str = "writing.json"
    # True only when this run created config.yaml itself (fresh clone).
    first_run: bool = False
    min_score: int = 60
    db_path: str = "jobs.db"
    profile_path: str = str(DEFAULT_PROFILE_PATH)
    resume_path: str = "resume.json"
    language: str = "en"
    resume_paths: dict = field(default_factory=dict)
    applicant_path: str = "applicant.yaml"
    # Facts for the cover letter that a resume cannot hold: availability,
    # what you are looking for, motivation. Optional. A German run looks for
    # <stem>.de.md first, then falls back to this file.
    cover_brief_path: str = "cover_letter_brief.md"
    output_dir: str = "applications"
    raw: dict = field(default_factory=dict)
    path: str = ""

    @property
    def active_model(self) -> str:
        """The model the current backend will actually use.

        Each backend names its model in its own field, so `model` alone is
        the API's and says nothing about a run on either CLI.
        """
        backend = (self.backend or "api").lower()
        if backend in {"claude-cli", "claude-code", "cli"}:
            return self.cli_model
        if backend in {"antigravity", "antigravity-cli", "agy"}:
            return self.agy_model
        if backend in {"gemini", "gemini-api", "google"}:
            return self.gemini_model
        return self.model

    @property
    def greenhouse_boards(self) -> list[str]:
        return list(self.sources.get("greenhouse", []) or [])

    @property
    def lever_sites(self) -> list[str]:
        return list(self.sources.get("lever", []) or [])

    @property
    def ashby_orgs(self) -> list[str]:
        return list(self.sources.get("ashby", []) or [])

    @property
    def smartrecruiters_companies(self) -> list[str]:
        return list(self.sources.get("smartrecruiters", []) or [])

    @property
    def adzuna(self) -> dict:
        return dict(self.sources.get("adzuna", {}) or {})

    @property
    def arbeitsagentur(self) -> dict:
        return dict(self.sources.get("arbeitsagentur", {}) or {})

    @property
    def arbeitnow(self) -> dict:
        return dict(self.sources.get("arbeitnow", {}) or {})

    @property
    def germantechjobs(self) -> dict:
        return dict(self.sources.get("germantechjobs", {}) or {})

    def resume_for(self, language: str = "en") -> str:
        """The master resume to tailor from, for one output language.

        A German application wants German source material: the sections
        copied verbatim from the master (projects, thesis, languages) are not
        translated by the model, so tailoring a German resume from the
        English master produces a half-English document. Falling back
        silently would hide that, so a missing master is an error that says
        what to do about it.
        """
        if not language or language == "en":
            return self.resume_path

        explicit = (self.resume_paths or {}).get(language)
        if explicit:
            return explicit

        # Convention: resume.json -> resume.de.json, alongside it.
        base = Path(self.resume_path)
        guess = base.parent / f"{base.stem}.{language}{base.suffix}"
        if guess.exists():
            return str(guess)

        raise ConfigError(
            f"No {language} master resume. Tailoring in {language} needs one, "
            f"because the sections copied verbatim from the master are not "
            f"translated. Create {guess}, or point at it in config.yaml:\n"
            f"  resume_paths:\n"
            f"    {language}: path/to/your-resume.{language}.json"
        )

    def load_cover_brief(self, language: str = "en") -> str:
        base = Path(self.cover_brief_path)
        candidates = [base.with_name(f"{base.stem}.{language}{base.suffix}"), base]
        for path in candidates:
            if path.exists():
                return path.read_text(encoding="utf-8").strip()
        return ""

    def load_profile(self) -> str:
        path = Path(self.profile_path)
        if not path.exists():
            raise ConfigError(
                f"Profile not found at {path}. Copy profile.example.md to {path} "
                "and fill in your background — the scorer needs it."
            )
        text = path.read_text(encoding="utf-8").strip()
        if not text:
            raise ConfigError(f"Profile at {path} is empty.")
        return text


def load_config(path: str | os.PathLike | None = None) -> Config:
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    if not cfg_path.exists():
        raise ConfigError(
            f"Config not found at {cfg_path}. Copy config.example.yaml to {cfg_path} "
            "and edit the watchlist."
        )
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"{cfg_path} must be a YAML mapping.")

    raw_filters = data.get("filters") or {}
    if not isinstance(raw_filters, dict):
        raise ConfigError("`filters` must be a mapping.")

    known = {f.name for f in Filters.__dataclass_fields__.values()}
    unknown = set(raw_filters) - known
    if unknown:
        raise ConfigError(
            f"Unknown filter key(s): {', '.join(sorted(unknown))}. "
            f"Valid keys: {', '.join(sorted(known))}."
        )

    filters = Filters(
        min_salary=raw_filters.get("min_salary"),
        locations=[s.lower() for s in raw_filters.get("locations", []) or []],
        remote_only=bool(raw_filters.get("remote_only", False)),
        title_include=[s.lower() for s in raw_filters.get("title_include", []) or []],
        title_exclude=[s.lower() for s in raw_filters.get("title_exclude", []) or []],
        max_age_days=raw_filters.get("max_age_days"),
    )

    return Config(
        sources=data.get("sources") or {},
        filters=filters,
        model=data.get("model") or DEFAULT_MODEL,
        backend=(data.get("backend") or DEFAULT_BACKEND).lower(),
        cli_model=data.get("cli_model") or DEFAULT_CLI_MODEL,
        cli_timeout=int(data.get("cli_timeout", 300)),
        concurrency=max(1, int(data.get("concurrency", 4))),
        agy_model=data.get("agy_model") or DEFAULT_AGY_MODEL,
        agy_timeout=int(data.get("agy_timeout", 600)),
        gemini_model=data.get("gemini_model") or DEFAULT_GEMINI_MODEL,
        writing_path=data.get("writing_path") or "writing.json",
        min_score=int(data.get("min_score", 60)),
        db_path=data.get("db_path") or "jobs.db",
        profile_path=data.get("profile_path") or str(DEFAULT_PROFILE_PATH),
        cover_brief_path=data.get("cover_brief_path") or "cover_letter_brief.md",
        resume_path=data.get("resume_path") or "resume.json",
        language=(data.get("language") or "en").lower(),
        resume_paths=data.get("resume_paths") or {},
        applicant_path=data.get("applicant_path") or "applicant.yaml",
        output_dir=data.get("output_dir") or "applications",
        raw=data,
        path=str(cfg_path),
    )


DEFAULT_CONFIG_TEXT = """# Created automatically on first run. Edit freely, or use /settings.
# backend: claude-cli (Claude Code CLI) | antigravity (Gemini via agy)
#          api (ANTHROPIC_API_KEY) | gemini (GEMINI_API_KEY)
backend: claude-cli
cli_model: sonnet
agy_model: gemini-3.8-flash-high
language: en
min_score: 60
db_path: jobs.db
profile_path: profile.md
resume_path: resume.json
applicant_path: applicant.yaml
output_dir: applications
sources:
  arbeitsagentur:
    where: ""
    umkreis: 100
    max_days_old: 45
    exclude_staffing: true
    queries:
      - "Softwareentwickler"
filters:
  title_exclude: [intern, internship]
"""


def ensure_config(path: str | os.PathLike | None = None) -> Config:
    """Load config, creating a sane default first if there is none.

    A fresh clone must be able to start the server and reach onboarding;
    demanding a hand-copied config.yaml before that was the old wall.
    """
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    created = False
    if not cfg_path.exists():
        cfg_path.write_text(DEFAULT_CONFIG_TEXT, encoding="utf-8")
        created = True
    config = load_config(cfg_path)
    config.first_run = created
    return config
