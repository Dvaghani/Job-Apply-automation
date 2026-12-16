"""Reading and writing the tunable parts of config.yaml.

Only the parts worth tuning from a page: which model runs the pipeline,
what to search for, what to throw away, and the score cut-off. The rest of
setup — file paths, API credentials — stays in the file, where changing it
is a deliberate act.

Which backend to use is on the page because it is a thing you switch, not a
thing you set up once: it names a CLI that is either installed or not, and
naming one reveals nothing. The credentials behind it stay where they were —
a key is never read out, and no backend is configured from here.

Credentials are never read out to the browser. A page that renders an API
key into its own HTML has published it to anything that can see the page.
The one credential that can be *entered* here, the MCP server's token, is
write-only for that reason: `read` reports whether one is saved and never
what it is. It is also tied to the server it was entered for — pointing the
source at another address does not carry the token along.

`config.yaml` is hand-maintained and its comments are half its
documentation ("Adzuna requires every word in a query to match, so keep them
short"). Rewriting it with a plain YAML dump would throw all of that away, so
edits round-trip through ruamel and the previous version is kept alongside.

Only edits, though. The pipeline loads the file with PyYAML, which follows
YAML 1.1: there `no` is false and `12:30` is 750, where ruamel sees two
strings. So what the page *shows* is read with PyYAML too, or it would
report something other than what runs, and what it *writes* is quoted
wherever PyYAML would take it for anything but the text that was typed.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urlsplit

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from .resume import DEFAULT_STYLE, STYLES
from .config import (
    DEFAULT_AGY_MODEL,
    DEFAULT_BACKEND,
    DEFAULT_CLI_MODEL,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_MODEL,
    MCP_SLOT,
    load_config,
    mcp_slots,
    source_on,
)

MCP_GROUP = "MCP scraper"


@dataclass(frozen=True)
class Setting:
    """One editable value, and enough about it for a page to render it."""

    path: tuple[str, ...]
    label: str
    # "list" | "text" | "int" | "bool" | "choice"
    # "model"   a model id: picked from the provider's live list, or typed
    # "secret"  write-only: read as "is one saved?", never as its value
    # "url"     an address, refused if it carries a key in its query
    # "json"    a JSON object kept as text
    kind: str
    group: str
    help: str = ""
    minimum: int | None = None
    maximum: int | None = None
    placeholder: str = ""
    # For "choice": (stored value, label shown) pairs, in display order.
    choices: tuple[tuple[str, str], ...] = ()
    # Shown when the key is absent from the file. The point is that the page
    # reports what the pipeline would actually use, not an empty box.
    default: str = ""
    # For "model": the backend whose models this names.
    backend: str = ""

    @property
    def key(self) -> str:
        return ".".join(self.path)


SETTINGS: list[Setting] = [
    # -- which model does the scoring and tailoring ---------------------
    Setting(
        ("backend",), "Backend", "choice", "Model",
        "Which model runs scoring and tailoring, and how it is billed. "
        "Both CLI backends need their own CLI installed and signed in; "
        "neither needs an API key. Takes effect when the dashboard restarts.",
        choices=(
            ("claude-cli", "Claude Code CLI — runs on a Claude Pro/Max plan"),
            ("antigravity", "Antigravity CLI — runs Gemini on a Google account"),
            ("api", "Anthropic API — needs ANTHROPIC_API_KEY and credits"),
            ("gemini", "Gemini API — needs GEMINI_API_KEY"),
        ),
        default=DEFAULT_BACKEND,
    ),
    # One model field per backend. Their options come from the provider when
    # the page asks (see model_catalog): a list written down here would be
    # out of date by the next release.
    Setting(
        ("cli_model",), "Claude CLI model", "model", "Model",
        "Which model the Claude Code CLI is asked for. Automatic lets the CLI "
        "use its own default.",
        default=DEFAULT_CLI_MODEL, backend="claude-cli",
    ),
    Setting(
        ("agy_model",), "Antigravity model", "model", "Model",
        "Reasoning effort is part of the model id here rather than a separate "
        "setting. Automatic lets the CLI use its own default.",
        default=DEFAULT_AGY_MODEL, backend="antigravity",
    ),
    Setting(
        ("model",), "Anthropic API model", "model", "Model",
        "Automatic uses the newest Opus your key can reach. Scoring quality "
        "is the point of that stage; pick a smaller model to cut cost.",
        default=DEFAULT_MODEL, backend="api",
    ),
    Setting(
        ("gemini_model",), "Gemini API model", "model", "Model",
        "Automatic uses the newest stable Flash model your key can reach.",
        default=DEFAULT_GEMINI_MODEL, backend="gemini",
    ),

    Setting(
        ("concurrency",), "Parallel workers", "int", "Model",
        "How many jobs to score at once. Each call is its own process, so the "
        "waiting overlaps — and on the CLI backends most of a call is startup. "
        "Raise it to go faster, lower it if the backend starts refusing on "
        "rate limits or quota.",
        minimum=1, maximum=16, default="4",
    ),

    # -- what reaches the review queue ---------------------------------
    Setting(
        ("min_score",), "Minimum score", "int", "Review",
        "Jobs below this are scored but kept out of the review queue. "
        "They are not rejected — they wait in the Below tab.",
        minimum=0, maximum=100, default="60",
    ),

    # -- how a tailored resume looks -------------------------------------
    Setting(
        ("resume_style",), "Resume style", "choice", "Resume",
        "The layout of every resume tailored from now on. A resume already "
        "made can be switched on its Edit resume page, without AI.",
        choices=tuple(STYLES.items()),
        default=DEFAULT_STYLE,
    ),

    # -- applying to approved jobs ----------------------------------------
    Setting(
        ("apply", "send"), "Send applications by itself", "bool", "Applying",
        "On: when a form is filled and nothing needs you, Apply presses Submit. "
        "Off: it stops just before, and you press Send on the dashboard.",
        default="false",
    ),
    Setting(
        ("apply", "check_drafts"), "Check AI-written answers first", "bool", "Applying",
        "Answers the AI wrote to open questions wait for you before the form is sent.",
        default="true",
    ),
    Setting(
        ("apply", "watch_first"), "Watch the first applications", "int", "Applying",
        "Until this many have been sent, the browser window is shown and nothing "
        "is sent by itself, whatever the switch above says.",
        minimum=0, maximum=100, default="3",
    ),
    Setting(
        ("apply", "watch_always"), "Watch every application", "bool", "Applying",
        "Always show the window and stop before Submit, as for the first ones.",
        default="false",
    ),
    Setting(
        ("apply", "daily_limit"), "At most per day", "int", "Applying",
        "Applications sent per day, all portals together.",
        minimum=1, maximum=500, default="30",
    ),
    Setting(
        ("apply", "pause_seconds"), "Pause between applications (seconds)", "int", "Applying",
        "Portals notice a burst of applications.", minimum=0, maximum=3600, default="60",
    ),
    Setting(
        ("apply", "browser"), "Browser", "choice", "Applying",
        "Which browser jobpipe's window is. Each keeps its own sign-ins. Firefox "
        "and WebKit are Playwright's own builds: install one with "
        "`.venv/bin/python -m playwright install firefox`.",
        choices=(("chromium", "Chromium"), ("chrome", "Google Chrome (installed)"),
                 ("msedge", "Microsoft Edge (installed)"), ("firefox", "Firefox"),
                 ("webkit", "WebKit (Safari's engine)")),
        default="chromium",
    ),
    Setting(
        ("apply", "wait_for_you"), "Wait for me at a CAPTCHA or sign-in", "bool", "Applying",
        "On: the form stays open in the window, you get a notification, and once "
        "you've solved the CAPTCHA or signed in, Apply carries on by itself. Off, or "
        "with the window hidden: the job is set aside as Needs you. jobpipe never "
        "solves a CAPTCHA or types a password itself.",
        default="true",
    ),
    Setting(
        ("apply", "wait_minutes"), "How long to wait for you (minutes)", "int", "Applying",
        "Then the job is set aside as Needs you, and the next one starts.",
        minimum=1, maximum=120, default="10",
    ),
    Setting(
        ("apply", "local_model"), "Local model for drop-downs", "text", "Applying",
        "An Ollama model on this computer, e.g. qwen2.5:7b. It picks drop-down "
        "answers the rules don't know (degree, language level) from your profile, "
        "for free, without it leaving your computer. Empty: those wait for you. "
        "Its picks count as AI answers.",
        placeholder="qwen2.5:7b", default="",
    ),
    Setting(
        ("apply", "local_url"), "Ollama address", "url", "Applying",
        "Where Ollama runs. Empty: on this computer, its usual address.",
        placeholder="http://127.0.0.1:11434", default="",
    ),
    Setting(
        ("apply", "show_browser"), "Show the browser window", "bool", "Applying",
        "Off runs it out of sight. Some portals refuse a hidden browser.",
        default="true",
    ),

    # -- a switch per source ---------------------------------------------
    # Apart from the sources themselves, so that switching one off and on
    # again loses nothing. The MCP source keeps its own `enabled`.
    *(
        Setting(("sources", "enabled", slug), "Use this source", "bool", group,
                default="true")
        for group, slug in (
            ("Bundesagentur für Arbeit", "arbeitsagentur"),
            ("Adzuna", "adzuna"),
            ("Arbeitnow", "arbeitnow"),
            ("GermanTechJobs", "germantechjobs"),
            ("Greenhouse", "greenhouse"),
            ("Lever", "lever"),
            ("Ashby", "ashby"),
            ("SmartRecruiters", "smartrecruiters"),
        )
    ),

    # -- the primary search --------------------------------------------
    Setting(
        ("sources", "arbeitsagentur", "queries"), "Search terms", "list",
        "Bundesagentur für Arbeit",
        "One search per term. Probe them: a term returning thousands is too "
        "broad and will fill the queue with roles you do not want.",
    ),
    Setting(
        ("sources", "arbeitsagentur", "where"), "Near", "text",
        "Bundesagentur für Arbeit", placeholder="Chemnitz",
    ),
    Setting(
        ("sources", "arbeitsagentur", "umkreis"), "Radius (km)", "int",
        "Bundesagentur für Arbeit", "Empty leaves it to the register.",
        minimum=0, maximum=200, placeholder="Not set",
    ),
    Setting(
        ("sources", "arbeitsagentur", "max_days_old"), "Posted within (days)", "int",
        "Bundesagentur für Arbeit", minimum=0, maximum=100,
    ),
    Setting(
        ("sources", "arbeitsagentur", "exclude_staffing"),
        "Exclude staffing agencies", "bool", "Bundesagentur für Arbeit",
        "Drops Zeitarbeit and private recruiters at the source — the same "
        "role relisted by six agencies, none of whom are hiring.",
        default="true",
    ),

    # -- the backstop ---------------------------------------------------
    Setting(
        ("sources", "adzuna", "queries"), "Search terms", "list", "Adzuna",
        "Every word in a term must match, so keep them short. Broad single "
        "words are what filled the queue with unrelated roles.",
    ),
    Setting(("sources", "adzuna", "where"), "Near", "text", "Adzuna"),
    Setting(
        ("sources", "adzuna", "distance"), "Radius (km)", "int", "Adzuna",
        "Empty uses Adzuna's own radius, which is small.",
        minimum=0, maximum=200, placeholder="Not set",
    ),

    # -- boards fetched whole, then filtered ----------------------------
    Setting(
        ("sources", "arbeitnow", "keywords"), "Keep titles matching", "list",
        "Arbeitnow",
        "This board is fetched whole and filtered here, so a loose list "
        "lets in everything it carries.",
    ),
    Setting(
        ("sources", "arbeitnow", "location_contains"), "Keep locations matching",
        "list", "Arbeitnow",
    ),
    Setting(
        ("sources", "germantechjobs", "keywords"), "Keep titles matching", "list",
        "GermanTechJobs",
        "All IT already, so filter on what you actually do rather than on "
        "'software' or 'engineer'.",
    ),

    # -- per-company ATS feeds -------------------------------------------
    Setting(("sources", "greenhouse"), "Board tokens", "list", "Greenhouse",
            placeholder="stripe"),
    Setting(("sources", "lever"), "Company slugs", "list", "Lever"),
    Setting(("sources", "ashby"), "Company slugs", "list", "Ashby",
            placeholder="linear"),
    Setting(("sources", "smartrecruiters"), "Company slugs", "list",
            "SmartRecruiters", placeholder="ContinentalAG"),

    # -- a scraping service, reached over MCP ------------------------------
    Setting(
        ("sources", "mcp", "name"), "Name", "text", MCP_GROUP,
        "Only to tell your setups apart, for example StepStone. Ingest "
        "reports problems under it.",
        placeholder="StepStone",
    ),
    Setting(
        ("sources", "mcp", "enabled"), "Use this source", "bool", MCP_GROUP,
        "Off keeps everything below but leaves it out of Ingest. Each target "
        "is a paid call on most services.",
    ),
    Setting(
        ("sources", "mcp", "provider"), "Provider", "choice", MCP_GROUP,
        choices=(
            ("apify", "Apify"),
            ("custom", "Your own MCP server"),
        ),
        default="apify",
    ),
    Setting(
        ("sources", "mcp", "url"), "Server address", "url", MCP_GROUP,
        "Leave empty for the provider's own address. https only, except for "
        "a server on this computer.",
    ),
    Setting(
        ("sources", "mcp", "token"), "Access token", "secret", MCP_GROUP,
        "Saved to config.yaml and never shown again. It is only ever sent to "
        "the address it was saved with.",
    ),
    Setting(
        ("sources", "mcp", "tool"), "Tool", "text", MCP_GROUP,
        "Which of the server's tools to call. Test connection lists them.",
    ),
    Setting(
        ("sources", "mcp", "arguments"), "Tool arguments", "json", MCP_GROUP,
        "The scraper's own input, as JSON. Every job it returns is kept, so "
        "set how many you want here (for example max_results). {target} is "
        "replaced by each target in turn.",
    ),
    Setting(
        ("sources", "mcp", "targets"), "Targets", "list", MCP_GROUP,
        "One paid call each: a search word, or the address of a results "
        "page. Leave empty if the arguments do not use {target}.",
        placeholder="Computer Vision",
    ),

    # -- hard filters, applied before any model call ---------------------
    Setting(
        ("filters", "title_exclude"), "Reject titles containing", "list", "Filters",
        "Free and applied before anything is scored.",
    ),
    Setting(
        ("filters", "title_include"), "Require titles to contain", "list", "Filters",
        "Leave empty to allow any title.",
    ),
    Setting(
        ("filters", "locations"), "Allowed locations", "list", "Filters",
        "Leave empty to allow anywhere. GermanTechJobs publishes no location, "
        "so setting this rejects all of it.",
    ),
    Setting(
        ("filters", "max_age_days"), "Reject older than (days)", "int", "Filters",
        minimum=0, maximum=365,
    ),
    Setting(
        ("filters", "min_salary"), "Salary floor", "int", "Filters",
        "Only judged when a posting states a salary — most do not.",
        minimum=0, maximum=1_000_000,
    ),
    Setting(("filters", "remote_only"), "Remote only", "bool", "Filters"),
]

BY_KEY = {s.key: s for s in SETTINGS}


@dataclass(frozen=True)
class Source:
    """One place jobs come from, as the page introduces it."""

    group: str         # matches Setting.group
    slug: str          # the card's anchor
    description: str
    # Sources with a single short list sit two to a row.
    wide: bool = True

    @property
    def switch(self) -> str:
        """The setting that turns this source on and off."""
        return "sources.mcp.enabled" if self.slug == "mcp" else f"sources.enabled.{self.slug}"


SOURCES: list[Source] = [
    Source("Bundesagentur für Arbeit", "arbeitsagentur",
           "Germany's federal job register. Free, no key, and it links to "
           "the employer."),
    Source("Adzuna", "adzuna",
           "Broad aggregator covering many countries. Its API keys stay in "
           "config.yaml or the environment."),
    Source("Arbeitnow", "arbeitnow",
           "Open German job board with full descriptions. No key."),
    Source("GermanTechJobs", "germantechjobs",
           "Small German board, all IT, usually states a salary. No key."),
    Source("Greenhouse", "greenhouse",
           "Companies you watch: the name after boards.greenhouse.io/",
           wide=False),
    Source("Lever", "lever",
           "Companies you watch: the name after jobs.lever.co/", wide=False),
    Source("Ashby", "ashby",
           "Companies you watch: the name after jobs.ashbyhq.com/",
           wide=False),
    Source("SmartRecruiters", "smartrecruiters",
           "Companies you watch: the name after careers.smartrecruiters.com/. "
           "Best European coverage of the four.", wide=False),
    Source(MCP_GROUP, "mcp",
           "Any other site, through a scraping service you have an account "
           "with (Apify) or your own MCP server."),
]

GROUP_ORDER = ["Model", "Review", "Resume", "Applying", *(s.group for s in SOURCES), "Filters"]


class SettingsError(RuntimeError):
    """The edit was refused. The file on disk is unchanged."""

    # The setting it is about, when it is about one.
    key: str = ""


# A key with nothing after it, then (past blanks and comments) its first item.
_FIRST_ITEM = re.compile(
    r"^( *)[^\s#-][^\n]*:[ ]*(?:#[^\n]*)?\n(?:[ ]*(?:#[^\n]*)?\n)*( *)- ", re.M
)


def _yaml(text: str = "") -> YAML:
    y = YAML()
    y.preserve_quotes = True
    y.width = 4096  # do not re-wrap long lines that were fine as they were
    # ruamel puts list items level with their key unless told otherwise, so
    # changing one number would re-indent every list in the file. Follow
    # whichever way this file is written.
    found = _FIRST_ITEM.search(text)
    offset = len(found[2]) - len(found[1]) if found else 2
    if offset > 0:
        y.indent(mapping=2, sequence=offset + 2, offset=offset)
    return y


def _dig(data, path: tuple[str, ...]):
    node = data
    for part in path:
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def check_slot(slot) -> str:
    """`slot` if it names an MCP setup (mcp, mcp_2, … mcp_20), else refused."""
    slot = str(slot or "mcp")
    if not MCP_SLOT.match(slot):
        raise SettingsError(f"Not a scraper setup: {slot}")
    return slot


def _at(path: tuple[str, ...], slot: str = "mcp") -> tuple[str, ...]:
    """A setting's place in the file, in the MCP setup `slot` if it is one."""
    if path[:2] == ("sources", "mcp"):
        return ("sources", slot, *path[2:])
    return path


def mcp_setups(config_path: str | Path) -> list[dict]:
    """The MCP setups saved, for the page to switch between."""
    path = Path(config_path)
    sources = _dig(_load(path), ("sources",)) if path.exists() else None
    out = []
    for n, key in enumerate(mcp_slots(sources if isinstance(sources, dict) else {})):
        block = sources[key]
        name = str(block.get("name") or "").strip()
        out.append({"slot": key, "name": name or f"Setup {n + 1}",
                    "enabled": mcp_enabled(block)})
    return out


def next_slot(config_path: str | Path) -> str | None:
    """The key a new MCP setup would be saved under, or None if all are taken."""
    taken = {s["slot"] for s in mcp_setups(config_path)}
    for key in ["mcp", *(f"mcp_{n}" for n in range(2, 21))]:
        if key not in taken:
            return key
    return None


# Query parameters that carry a credential, by the names services give them.
_SECRET_PARAM = re.compile(
    r"token|secret|passw|auth|signature|api[-_]?key|access[-_]?key|^key$", re.I
)
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def mask_url(url: str) -> str:
    """The address with any credential in it replaced by ***.

    Some services document `?token=...` addresses, so one may well be in a
    hand-written file. The page still has to show the address.
    """
    base, mark, query = url.partition("?")
    base = re.sub(r"(?<=//)[^/@]*@", "***@", base)
    if not mark:
        return base
    parts = []
    for part in query.split("&"):
        name, eq, _ = part.partition("=")
        parts.append(f"{name}=***" if eq and _SECRET_PARAM.search(name) else part)
    return base + mark + "&".join(parts)


def origin(url: str) -> str:
    """scheme://host:port, normalized so two spellings compare equal, or ""."""
    try:
        parts = urlsplit(url)
        port = parts.port or {"https": 443, "http": 80}.get(parts.scheme)
    except ValueError:
        return ""
    if not parts.scheme or not parts.hostname:
        return ""
    return f"{parts.scheme}://{parts.hostname.lower()}:{port}"


def mcp_providers() -> dict:
    """What each MCP provider defaults to. Imported late: only the MCP card
    needs it, and the rest of the page must work without it."""
    from .sources import mcp

    return mcp.PROVIDERS


def mcp_provider(block: dict) -> str:
    """The provider a saved block names. Naming none means "custom" to the
    pipeline; the page's own starting choice only applies to a new block."""
    return str(block.get("provider") or "custom").strip().lower()


def mcp_origin(block: dict) -> str:
    """Where an `mcp:` block connects to, its provider's default included."""
    url = str(block.get("url") or "").strip()
    if not url:
        url = str((mcp_providers().get(mcp_provider(block)) or {}).get("url") or "")
    return origin(url)


def _load(path: Path) -> dict:
    """The file as the pipeline sees it (see the module docstring)."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        # Where, but not what: the line may be the token's.
        mark = getattr(exc, "problem_mark", None)
        where = f" (line {mark.line + 1})" if mark else ""
        raise SettingsError(f"{path.name} is not valid YAML{where}") from None
    return data if isinstance(data, dict) else {}


def _quoted(text: str) -> str:
    """`text`, marked for quoting if the pipeline would read it as anything
    else: a country code of `no` is a filter that rejects everything."""
    try:
        same = yaml.safe_load(text) == text
    except yaml.YAMLError:
        same = False
    return text if same else DoubleQuotedScalarString(text)


def saved_mcp(config_path: str | Path, slot: str = "mcp") -> dict:
    """An MCP setup's block as saved, token included. For the server only:
    this must never be put in a response."""
    path = Path(config_path)
    block = _dig(_load(path), ("sources", check_slot(slot))) if path.exists() else None
    return dict(block) if isinstance(block, dict) else {}


def _as_list(value) -> list[str]:
    if isinstance(value, str):
        value = value.splitlines()
    if not isinstance(value, list):
        return []
    return [t for t in (str(v).strip() for v in value if v is not None) if t]


SWITCHED_OFF = "Switched off"


def source_status(config_path: str | Path) -> dict[str, dict]:
    """Whether each source would fetch anything, and why not if it wouldn't.

    Mirrors what ingest acts on, not merely which keys exist: terms without
    credentials fetch nothing, and a page calling that "configured" would be
    hiding the one thing worth knowing.
    """
    data = _load(Path(config_path))

    def block(name: str) -> dict:
        found = _dig(data, ("sources", name))
        return found if isinstance(found, dict) else {}

    def count(items: list, noun: str) -> str:
        return f"{len(items)} {noun}{'' if len(items) == 1 else 's'}"

    out: dict[str, dict] = {}

    def report(slug: str, configured: bool, note: str, found: int) -> None:
        if not source_on(_dig(data, ("sources",)), slug):
            configured, note = False, SWITCHED_OFF
        out[slug] = {"configured": configured, "note": note,
                     "count": found if configured else 0}

    terms = _as_list(block("arbeitsagentur").get("queries"))
    report("arbeitsagentur", bool(terms),
           count(terms, "search term") if terms else "Add a search term to use it",
           len(terms))

    az = block("adzuna")
    terms = _as_list(az.get("queries"))
    keys = all(az.get(k) or os.environ.get(f"ADZUNA_{k.upper()}")
               for k in ("app_id", "app_key"))
    if terms and keys:
        report("adzuna", True, count(terms, "search term"), len(terms))
    elif terms:
        report("adzuna", False, "Search terms are set, but its API keys are missing", 0)
    else:
        report("adzuna", False, "Add a search term to use it" if keys
               else "Needs a free API key and a search term", 0)

    # Both boards are fetched as soon as their block exists, filtered or not.
    for slug in ("arbeitnow", "germantechjobs"):
        present = block(slug)
        words = _as_list(present.get("keywords"))
        report(slug, bool(present),
               (count(words, "keyword") if words else "Everything on the board")
               if present else "Add a keyword to use it", len(words))

    for slug in ("greenhouse", "lever", "ashby", "smartrecruiters"):
        names = _as_list(_dig(data, ("sources", slug)))
        report(slug, bool(names),
               (f"{len(names)} compan{'y' if len(names) == 1 else 'ies'}")
               if names else "Add a company to use it", len(names))

    # Every setup counts: the card is on if any of them would fetch.
    sources = _dig(data, ("sources",))
    slots = mcp_slots(sources if isinstance(sources, dict) else {}) or ["mcp"]
    states = [(_mcp_status(block(key)), block(key)) for key in slots]
    working = [(note, b) for (ok, note), b in states if ok]
    if len(slots) == 1 or not working:
        configured, note = states[0][0] if not working else (True, working[0][0])
    else:
        configured = True
        note = f"{len(working)} of {len(slots)} setups on"
    out["mcp"] = {"configured": configured, "note": note,
                  "count": sum(len(_as_list(b.get("targets"))) or 1 for _, b in working)}
    return out


def plain(message) -> str:
    """An adapter's message without the backticks it puts round config keys."""
    return re.sub(r"`(\w+):?`", r"\1", str(message))


def _mcp_status(block: dict) -> tuple[bool, str]:
    if not block:
        return False, "Needs an account with a scraping service"
    if not mcp_enabled(block):
        return False, SWITCHED_OFF
    from .sources.base import SourceError

    try:
        from .sources import mcp

        # The same check ingest and doctor make, so the three cannot disagree.
        mcp.check_config(block)
    except ImportError:
        return False, "MCP support is not installed"
    except SourceError as exc:
        return False, f"Switched on, but {plain(exc)}"
    targets = _as_list(block.get("targets"))
    return True, f"{len(targets) or 1} target{'s' if len(targets) > 1 else ''}"


def read(config_path: str | Path, slot: str = "mcp") -> dict:
    """Current values for everything editable, keyed by dotted path. The MCP
    settings are those of the setup `slot`."""
    slot = check_slot(slot)
    path = Path(config_path)
    if not path.exists():
        raise SettingsError(f"No config at {path}")
    data = _load(path)

    out = {}
    for setting in SETTINGS:
        where = _at(setting.path, slot)
        value = _dig(data, where)
        if setting.kind == "list":
            # Trimmed as the page trims it, so sending a list back unedited
            # does not count as an edit.
            out[setting.key] = _as_list(value)
        elif setting.kind == "bool":
            if setting.key == "sources.mcp.enabled":
                out[setting.key] = mcp_enabled(_dig(data, where[:-1]))
                continue
            if setting.path[:2] == ("sources", "enabled"):
                out[setting.key] = source_on(_dig(data, ("sources",)), setting.path[-1])
                continue
            # Absent is the default; written but empty is off, as ingest's
            # bool(block.get(key, default)) has it.
            parent = _dig(data, where[:-1])
            present = isinstance(parent, dict) and setting.path[-1] in parent
            out[setting.key] = bool(value) if present else setting.default == "true"
        elif setting.kind == "secret":
            out[setting.key] = bool(str(value or "").strip())
        elif setting.kind == "int":
            # Same reason as a choice: an absent key shows the default in
            # force, not a blank. A setting with no default is genuinely
            # unset, and shows as such.
            try:
                out[setting.key] = int(value)
            except (TypeError, ValueError):
                out[setting.key] = int(setting.default) if setting.default else None
        elif setting.kind == "choice":
            # An absent key shows the default the pipeline would fall back to,
            # so the page reports what is actually in force. A value the file
            # carries but this page does not offer is shown as-is rather than
            # snapped to the first option — the file is hand-editable and may
            # be ahead of this list.
            out[setting.key] = str(value) if value is not None else setting.default
            if setting.key == "sources.mcp.provider" and (
                block := _dig(data, where[:-1])
            ):
                out[setting.key] = mcp_provider(block)
        elif setting.kind == "model":
            # Blank means the same as absent to the pipeline.
            out[setting.key] = str(value or "").strip() or setting.default
        elif setting.kind == "url":
            out[setting.key] = mask_url(str(value or "").strip())
        elif setting.kind == "json" and isinstance(value, dict):
            # Written by hand as a YAML mapping, which is the nicer way to
            # write it there. The page edits it as text.
            out[setting.key] = json.dumps(value, ensure_ascii=False, default=str)
        else:
            out[setting.key] = (
                str(value).strip() if value is not None else setting.default
            )
    return out


def _clean(setting: Setting, raw):
    """One submitted value, coerced and checked, or a SettingsError."""
    if setting.kind == "list":
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list):
            raise SettingsError(f"{setting.label} must be a list")
        items = [str(v).strip() for v in raw]
        return [v for v in items if v]

    if setting.kind == "bool":
        return bool(raw)

    if setting.kind == "choice":
        value = str(raw or "").strip()
        allowed = {v for v, _ in setting.choices}
        if value not in allowed:
            raise SettingsError(
                f"{setting.label} must be one of: {', '.join(sorted(allowed))}"
            )
        return value

    if setting.kind == "int":
        if raw in (None, ""):
            return None
        if isinstance(raw, (bool, float)):
            raise SettingsError(f"{setting.label} must be a whole number")
        if isinstance(raw, str):
            raw = raw.strip()
            if not re.fullmatch(r"[+-]?\d+", raw):
                raise SettingsError(f"{setting.label} must be a whole number")
        try:
            number = int(raw)
        except (TypeError, ValueError):
            raise SettingsError(f"{setting.label} must be a whole number") from None
        if setting.minimum is not None and number < setting.minimum:
            raise SettingsError(f"{setting.label} must be at least {setting.minimum}")
        if setting.maximum is not None and number > setting.maximum:
            raise SettingsError(f"{setting.label} must be at most {setting.maximum}")
        return number

    value = str(raw or "").strip()

    if setting.kind == "model":
        # The id ends up on a command line for the CLI backends, where a
        # leading dash would be read as a flag.
        if not value:
            raise SettingsError(f"{setting.label} needs a model id")
        if re.search(r"\s", value) or not value.isprintable():
            raise SettingsError(f"{setting.label}: a model id has no spaces in it")
        if value.startswith("-"):
            raise SettingsError(f"{setting.label}: a model id cannot start with '-'")
        if len(value) > 200:
            raise SettingsError(f"{setting.label}: that is too long to be a model id")

    if setting.kind == "url" and value:
        _check_url(setting, value)

    if setting.kind == "json" and value:
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            raise SettingsError(
                f'{setting.label} must be a JSON object, like {{"url": "{{target}}"}}'
            )

    return value


def _check_url(setting: Setting, value: str) -> None:
    """Refuse an address that could not work or would leak. The message never
    repeats the address: it may be the very thing carrying a key."""
    try:
        parts = urlsplit(value)
        host, _ = parts.hostname, parts.port
    except ValueError:
        host = None
    if not host or parts.scheme not in ("http", "https") or re.search(r"\s", value):
        raise SettingsError(f"{setting.label} must be a full https:// address")
    if parts.scheme == "http" and host not in _LOCAL_HOSTS:
        raise SettingsError(
            f"{setting.label} must use https: the token would otherwise cross "
            "the network unencrypted"
        )
    if mask_url(value) != value:
        raise SettingsError(
            f"{setting.label} has a key or password in it. Put that in the "
            "Access token field and leave it out of the address"
        )


def clean_token(raw: str) -> str:
    """A pasted token, checked for what would break the header it goes in."""
    value = re.sub(r"^bearer\s+", "", str(raw).strip(), flags=re.I)
    if not re.fullmatch(r"[\x21-\x7e]{1,4096}", value):
        raise SettingsError(
            "Access token: that has spaces or characters no token has. Paste "
            "the token alone"
        )
    return value


# What the page sends to remove a saved secret. A blank box means "leave it",
# so removing one has to be said out loud.
CLEAR = {"clear": True}


def _secret_edit(raw, saved: str) -> tuple[bool, str | None]:
    """(is this an edit, new value or None to remove) for a secret field."""
    if raw == CLEAR:
        return bool(saved), None
    if isinstance(raw, str) and raw.strip():
        value = clean_token(raw)
        return value != saved, value
    return False, None


def _place(data, path: tuple[str, ...], value) -> None:
    """Set a value, creating the parents it needs."""
    if value is None and _dig(data, path[:-1]) is None:
        return  # nothing to remove, and no reason to create its parents
    node = data
    for part in path[:-1]:
        existing = node.get(part)
        if not isinstance(existing, dict):
            node[part] = {}
        node = node[part]
    leaf = path[-1]
    if isinstance(value, str):
        value = _quoted(value)
    elif isinstance(value, list):
        value = [_quoted(v) for v in value]

    # An empty optional becomes an absent key rather than a null, so the
    # file keeps reading the way a hand-written one would.
    if value is None or (isinstance(value, list) and not value and leaf not in node):
        node.pop(leaf, None)
        return
    if isinstance(node.get(leaf), list) and isinstance(value, list):
        # Mutate in place: replacing the node drops comments attached to it.
        node[leaf].clear()
        node[leaf].extend(value)
        return
    node[leaf] = value


# Requests run in parallel, and a save reads the file, edits it and puts it
# back: two at once would each undo the other. Re-entrant so api_settings can
# hold it across write, read and source_status without a competing save
# slipping in between.
_saving = threading.RLock()


def _backup_config(path: Path) -> None:
    """Write config.yaml.bak atomically without ever widening its permissions."""
    backup = path.with_suffix(path.suffix + ".bak")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".bak.tmp", dir=path.parent
    )
    tmp = Path(tmp_name)
    try:
        try:
            dst = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
        with path.open("rb") as src, dst:
            shutil.copyfileobj(src, dst)
        shutil.copystat(path, tmp)
        os.replace(tmp, backup)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write(config_path: str | Path, values: dict, slot: str = "mcp") -> list[str]:
    """Apply `values` to the config file. Returns the keys actually changed.
    The MCP settings among them go to the setup `slot`.

    Validated, backed up and written atomically, in that order: an edit that
    would not load is refused before the file is touched, and a crash
    mid-write cannot leave a half-written config behind.
    """
    with _saving:
        return _write(Path(config_path), values, check_slot(slot))


def _write(path: Path, values: dict, slot: str = "mcp") -> list[str]:
    current = read(path, slot)

    unknown = set(values) - set(BY_KEY)
    if unknown:
        raise SettingsError(f"Not a setting: {', '.join(sorted(unknown))}")

    raw_before = _load(path)
    before = dict(_dig(raw_before, ("sources", slot)) or {}) if isinstance(
        _dig(raw_before, ("sources", slot)), dict
    ) else {}
    text = path.read_text(encoding="utf-8")
    try:
        data = _yaml(text).load(text) or {}
    except Exception as exc:
        # ruamel is stricter than the pipeline about a key given twice.
        raise SettingsError(
            "config.yaml cannot be edited from here: "
            + without_secrets(str(exc), raw_before)
        ) from None

    changed = []
    for key, raw in values.items():
        setting = BY_KEY[key]
        if setting.kind == "secret":
            saved = str(before.get("token") or "").strip()
            edited, secret = _for_setting(setting, _secret_edit, raw, saved)
            if edited:
                changed.append(key)
                _place(data, _at(setting.path, slot), secret)
            continue
        # Validate what changed, not what was merely sent back. The page
        # submits every field on every save, and a value hand-written into
        # the file that this page does not list is still that file's
        # business — refusing it would make the page unable to save at all.
        if type(raw) is type(current.get(key)) and raw == current.get(key):
            continue
        cleaned = _for_setting(setting, _clean, setting, raw)
        if cleaned == current.get(key):
            continue
        if cleaned is None and _dig(data, _at(setting.path, slot)) is None:
            continue  # clearing a default that was never in the file
        changed.append(key)
        _place(data, _at(setting.path, slot), cleaned)

    if not changed:
        return []

    _keep_token_home(before, data, changed, values, slot)
    if not before:
        _complete_new_mcp(data, values, slot)
    _commit(path, text, data, raw_before)
    return changed


def remove_mcp(config_path: str | Path, slot: str) -> None:
    """Delete one MCP setup from the file, its token with it."""
    path = Path(config_path)
    slot = check_slot(slot)
    with _saving:
        raw_before = _load(path)
        text = path.read_text(encoding="utf-8")
        data = _yaml(text).load(text) or {}
        sources = data.get("sources") if isinstance(data, dict) else None
        if not isinstance(sources, dict) or slot not in sources:
            raise SettingsError("That scraper setup is not saved")
        del sources[slot]
        _commit(path, text, data, raw_before)


def _commit(path: Path, text: str, data, raw_before: dict) -> None:
    """Write the edited file in place of the old one, if it still loads."""
    # Render first, then check it still loads, then swap it in. Writing an
    # unloadable config would break every command including the one that
    # could fix it.
    temp = path.with_suffix(path.suffix + ".new")
    try:
        # Given the original's permissions before anything is written to it:
        # the file can hold credentials, and a config someone locked down
        # must not be readable for a moment either.
        temp.unlink(missing_ok=True)
        temp.touch(mode=0o600, exist_ok=False)
        shutil.copymode(path, temp)
        with temp.open("w", encoding="utf-8", newline="\n") as handle:
            _yaml(text).dump(data, handle)
        load_config(temp)
        _backup_config(path)
        os.replace(temp, path)
    except Exception as exc:
        # A YAML error quotes the line it failed on, which may be a key's.
        detail = without_secrets(str(exc), raw_before, data)
        raise SettingsError(f"Refused — the result would not load: {detail}") from exc
    finally:
        # Whatever went wrong, interrupts included: it is a copy of the token.
        temp.unlink(missing_ok=True)


def _for_setting(setting: Setting, check, *args):
    """Run a check, and have its refusal say which setting it was about."""
    try:
        return check(*args)
    except SettingsError as exc:
        exc.key = setting.key
        raise


def _complete_new_mcp(data, values: dict, slot: str = "mcp") -> None:
    """Spell out a first `mcp:` block's switch and provider.

    Without `enabled` the pipeline takes a block to be on. Someone who filled
    the card in and left it off would otherwise have switched it on.
    """
    block = _dig(data, ("sources", slot))
    if not isinstance(block, dict) or not block:
        return
    block.setdefault("enabled", bool(values.get("sources.mcp.enabled")))
    block.setdefault("provider", BY_KEY["sources.mcp.provider"].default)
    order = [s.path[-1] for s in SETTINGS if s.group == MCP_GROUP]
    data["sources"][slot] = {k: block[k] for k in order if k in block}


def _keep_token_home(
    before: dict, data, changed: list[str], values: dict, slot: str = "mcp",
) -> None:
    """Refuse to point a saved token at a server it was not entered for.

    The token is sent to whatever address the block names. Changing the
    address alone would hand one service's key to another on the next Ingest.
    """
    if not {"sources.mcp.url", "sources.mcp.provider"} & set(changed):
        return
    if not str(before.get("token") or "").strip():
        return
    raw = values.get("sources.mcp.token")
    if raw == CLEAR or (isinstance(raw, str) and raw.strip()):
        return
    old = mcp_origin(before)
    if old and old != mcp_origin(_dig(data, ("sources", slot)) or {}):
        refusal = SettingsError(
            f"The saved access token belongs to {old}. Enter the token for "
            "the new server, or clear the saved one"
        )
        refusal.key = "sources.mcp.token"
        raise refusal


def mcp_test_block(
    config_path: str | Path, form: dict, slot: str = "mcp",
) -> tuple[dict, str]:
    """The `mcp:` block to test for what the page has typed so far, plus a
    note when the saved token was left out of it.

    The page cannot send the saved token back, having never been given it, so
    it is added here, but only when the address is the one it was saved with.
    Otherwise typing another address and pressing Test would be a way to have
    the token delivered there.
    """
    saved = saved_mcp(config_path, slot)
    provider = _clean(BY_KEY["sources.mcp.provider"], form.get("provider"))
    url = str(form.get("url") or "").strip()
    saved_url = str(saved.get("url") or "").strip()
    if url and url == mask_url(saved_url):
        url = saved_url  # untouched, so the real one rather than the masked
    else:
        url = _clean(BY_KEY["sources.mcp.url"], url)
    block = {"provider": provider, "url": url, "token": ""}

    typed = str(form.get("token") or "").strip()
    if typed:
        block["token"] = clean_token(typed)
        return block, ""
    token = "" if form.get("clear_token") else str(saved.get("token") or "").strip()
    here = mcp_origin(block)
    at_home = bool(here) and here == mcp_origin(saved)
    if provider == "custom" and here and not at_home:
        # JOBPIPE_MCP_TOKEN belongs to no address in particular: the adapter
        # sends it to whichever one it is given. Saving the address is what
        # says this is the one it is meant for.
        env = mcp_providers()["custom"]["env"]
        if token or os.environ.get(env, "").strip():
            held = "The saved token" if token else f"The token in {env}"
            raise SettingsError(
                f"{held} was not sent, because this is not the saved server "
                "address. Type the token for this server, or save the address "
                "first and test again"
            )
    if not token:
        return block, ""
    if at_home:
        block["token"] = token
        return block, ""
    return block, (
        "The saved token was not sent, because it belongs to a different "
        "address. Enter the token for this one."
    )


def mcp_enabled(block: dict | None) -> bool:
    """Whether ingest will use this `mcp:` block, asked of the adapter itself:
    two opinions on what `enabled: n` means would show one and do the other."""
    if not isinstance(block, dict) or not block:
        return False
    try:
        from .sources import mcp
    except ImportError:
        return False
    return mcp.is_enabled(block)


# Provider credentials kept in the environment rather than config.yaml.
_ENV_SECRET_KEYS = (
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "ADZUNA_APP_ID",
    "ADZUNA_APP_KEY",
    "APIFY_TOKEN",
    "JOBPIPE_MCP_TOKEN",
)


def _url_secrets(url: str) -> set[str]:
    """Credentials embedded in a URL: userinfo and secret-named query values."""
    found: set[str] = set()
    match = re.search(r"//([^/@]+)@", url)
    if match:
        userinfo = match.group(1)
        found.add(userinfo)
        _, colon, password = userinfo.partition(":")
        if colon and password:
            found.add(password)
    _, mark, rest = url.partition("?")
    if mark:
        query = rest.partition("#")[0]
        for part in query.split("&"):
            name, eq, value = part.partition("=")
            if eq and _SECRET_PARAM.search(name) and value.strip():
                found.add(value)
        for name, value in parse_qsl(query, keep_blank_values=False):
            if _SECRET_PARAM.search(name) and value.strip():
                found.add(value)
    expanded: set[str] = set()
    for item in found:
        raw = item.strip()
        if not raw:
            continue
        decoded = unquote(raw).strip()
        expanded.update(v for v in (raw, decoded, quote(decoded, safe="")) if v)
    return expanded


def _collect_secrets(block, secrets: set[str], urls: list[str]) -> None:
    if not isinstance(block, dict):
        return
    for key in ("token", "app_id", "app_key"):
        value = str(block.get(key) or "").strip()
        if value:
            secrets.add(value)
            secrets.add(quote(value, safe=""))
    url = str(block.get("url") or "").strip()
    if url:
        if mask_url(url) != url:
            urls.append(url)
        secrets.update(_url_secrets(url))
    sources = block.get("sources")
    if isinstance(sources, dict):
        for name in ("adzuna", *mcp_slots(sources)):
            _collect_secrets(sources.get(name), secrets, urls)


def without_secrets(text: str, *blocks) -> str:
    secrets: set[str] = set()
    urls: list[str] = []
    for block in blocks:
        _collect_secrets(block, secrets, urls)
    env_keys = set(_ENV_SECRET_KEYS)
    try:
        env_keys.update(
            info["env"] for info in mcp_providers().values() if info.get("env")
        )
    except ImportError:
        pass
    for env_name in env_keys:
        value = (os.environ.get(env_name) or "").strip()
        if value:
            secrets.add(value)
            secrets.add(quote(value, safe=""))
    for url in sorted(set(urls), key=len, reverse=True):
        text = text.replace(url, mask_url(url))
    for secret in sorted(filter(None, secrets), key=len, reverse=True):
        text = text.replace(secret, "***")
    return text


def grouped() -> list[tuple[str, list[Setting]]]:
    """Settings in display order, for a page to render."""
    return [
        (group, [s for s in SETTINGS if s.group == group])
        for group in GROUP_ORDER
        if any(s.group == group for s in SETTINGS)
    ]
