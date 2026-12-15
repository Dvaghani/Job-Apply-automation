"""Config loading: watchlist, hard filters, and your profile."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

DEFAULT_CONFIG_PATH = Path("config.yaml")
DEFAULT_PROFILE_PATH = Path("profile.md")

# "Whatever is newest", worked out when a run starts (see model_catalog).
# No versioned id is a default anywhere: those are retired on the provider's
# schedule, and a default nobody chose then breaks every run.
AUTO = "auto"

# On the API "auto" is the newest Opus, because scoring quality is the whole
# point of this stage: a bad score wastes a real application slot. Set
# `model` in config.yaml to a Sonnet or Haiku id to cut cost.
DEFAULT_MODEL = AUTO

# Backend default. "claude-cli" runs on a Claude Pro/Max subscription via the
# Claude Code CLI; "antigravity" runs Gemini on a Google account via the
# Antigravity CLI; "api" needs ANTHROPIC_API_KEY and separate API credits.
DEFAULT_BACKEND = "api"
BACKENDS = ("claude-cli", "antigravity", "api", "gemini")
# "auto" here is the newest stable Flash.
DEFAULT_GEMINI_MODEL = AUTO
# An alias (opus/sonnet/haiku), which the CLI maps to the newest of that name.
DEFAULT_CLI_MODEL = "sonnet"
# "auto" leaves the choice to the CLI. `agy models` lists the ids. Reasoning
# effort is part of the id rather than a separate flag, so -high is a model
# choice, not a setting beside it.
DEFAULT_AGY_MODEL = AUTO

# Other spellings of a backend that config.yaml has always accepted.
BACKEND_ALIASES = {
    "claude-code": "claude-cli",
    "cli": "claude-cli",
    "antigravity-cli": "antigravity",
    "agy": "antigravity",
    "gemini-api": "gemini",
    "google": "gemini",
}


# An MCP setup's key under `sources:`. The first is `mcp`; more scraping
# setups (another actor, another site) sit beside it as `mcp_2`, `mcp_3`, …
MCP_SLOT = re.compile(r"^mcp(?:_([2-9]|1[0-9]|20))?$")


def mcp_slots(sources: dict | None) -> list[str]:
    """The keys of the MCP setups in `sources`, in order."""
    found = [k for k, v in (sources or {}).items()
             if isinstance(k, str) and MCP_SLOT.match(k) and isinstance(v, dict)]
    return sorted(found, key=lambda k: int(MCP_SLOT.match(k).group(1) or 1))


def canonical_backend(backend: str | None) -> str:
    """One of BACKENDS for any accepted spelling; an unknown name as it is."""
    name = (backend or DEFAULT_BACKEND).strip().lower()
    return BACKEND_ALIASES.get(name, name)


class ConfigError(RuntimeError):
    pass


def is_on(value) -> bool:
    """Whether a switch in the file is on. Words are checked because YAML
    loaders disagree on which of them are booleans. Left empty is off."""
    if isinstance(value, str):
        return value.strip().lower() not in {"", "false", "no", "n", "off", "0"}
    return bool(value)


def source_on(sources: dict | None, name: str) -> bool:
    """Whether `sources: enabled: <name>` leaves this source on.

    The switches have a mapping of their own because half the sources are
    plain lists, with no room for one. A source it does not mention is on.
    """
    switches = (sources or {}).get("enabled")
    return is_on(switches.get(name, True)) if isinstance(switches, dict) else True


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
    # The layout of a newly tailored resume: a key of resume.STYLES.
    resume_style: str = "modern"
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
        """The model setting that applies to the current backend.

        Each backend names its model in its own field, so `model` alone is
        the API's and says nothing about a run on either CLI. This is the
        setting, so it can be "auto": the dashboard shows it on every page
        load, and finding the concrete id may take a network call.
        """
        backend = canonical_backend(self.backend)
        if backend == "claude-cli":
            return self.cli_model
        if backend == "antigravity":
            return self.agy_model
        if backend == "gemini":
            return self.gemini_model
        return self.model

    def _source(self, name: str):
        """What a source is set up with, or None while it is switched off.

        Everything that fetches or reports asks through the properties below,
        so this one check is all that switching a source off takes.
        """
        return self.sources.get(name) if source_on(self.sources, name) else None

    @property
    def greenhouse_boards(self) -> list[str]:
        return list(self._source("greenhouse") or [])

    @property
    def lever_sites(self) -> list[str]:
        return list(self._source("lever") or [])

    @property
    def ashby_orgs(self) -> list[str]:
        return list(self._source("ashby") or [])

    @property
    def smartrecruiters_companies(self) -> list[str]:
        return list(self._source("smartrecruiters") or [])

    @property
    def adzuna(self) -> dict:
        return dict(self._source("adzuna") or {})

    @property
    def arbeitsagentur(self) -> dict:
        return dict(self._source("arbeitsagentur") or {})

    @property
    def arbeitnow(self) -> dict:
        return dict(self._source("arbeitnow") or {})

    @property
    def germantechjobs(self) -> dict:
        return dict(self._source("germantechjobs") or {})

    @property
    def mcp(self) -> dict:
        """The first scraping service reached over MCP (Apify, or your own)."""
        return dict(self.sources.get("mcp", {}) or {})

    @property
    def mcp_blocks(self) -> list[tuple[str, dict]]:
        """Every MCP setup, as (its key, its block): `mcp`, then `mcp_2`, …"""
        return [(key, dict(self.sources.get(key) or {})) for key in mcp_slots(self.sources)]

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
        resume_style=str(data.get("resume_style") or "modern"),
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
# Models: "auto" is the newest suitable one. cli_model takes an alias
# (opus | sonnet | haiku), which always follows the newest version.
cli_model: sonnet
agy_model: auto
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
