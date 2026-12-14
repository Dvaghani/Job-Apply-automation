"""Which models each backend offers, asked live instead of hardcoded.

A model id written into source code goes stale: the provider renames or
retires it and every call fails until someone edits the code. So nothing
here names a versioned model. The list comes from the provider, and "auto"
means "the newest suitable one, whatever it is called today".

Each backend answers differently:

- `antigravity` `agy models`, one "id<TAB>label" per line.
- `api`         the Anthropic Models API, through the SDK.
- `gemini`      GET v1beta/models on the Gemini API.
- `claude-cli`  has no list command, but reports its models when a program
                opens a session with it. That exchange is not a documented,
                stable interface, so anything unexpected in it falls back to
                the aliases the CLI has always taken.

A list that cannot be fetched is an answer too ("unavailable", and why), not
an exception: the settings page has to render either way.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import logging
import os
import queue
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .config import AUTO, canonical_backend
from .llm import LLMError, env_key, redact

__all__ = ["AUTO", "list_models", "resolve"]

log = logging.getLogger(__name__)

CACHE_SECONDS = 600
# After a failure, how long to answer from memory before trying again. A dead
# provider would otherwise cost every caller the full timeout.
COOLDOWN_SECONDS = 60
# `agy models` takes about two seconds. Anything near this is a stuck sign-in.
AGY_TIMEOUT = 20
# The Claude CLI answers in under a second and then needs a moment to close.
CLAUDE_TIMEOUT = 20
CLAUDE_EXIT_GRACE = 5
HTTP_TIMEOUT = 15
# Both APIs page, and are asked for 1000 models at a time. This only stops a
# server that never ends its list.
MAX_PAGES = 10

GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"

# Offered only when the Claude CLI will not say what it has.
CLI_ALIASES = (
    ("opus", "Opus (always the newest)"),
    ("sonnet", "Sonnet (always the newest)"),
    ("haiku", "Haiku (always the newest)"),
)

# The config.yaml key that names each backend's model, for error messages.
MODEL_KEYS = {
    "api": "model",
    "claude-cli": "cli_model",
    "antigravity": "agy_model",
    "gemini": "gemini_model",
}


class CatalogError(RuntimeError):
    """The list could not be fetched. The message is shown to the user."""


class _NotSetUp(CatalogError):
    """No key, or no CLI. Found out at no cost, so always checked afresh."""


@dataclass
class _Listing:
    models: list[dict]
    # What "auto" means for this backend, worked out while the provider's
    # full records are at hand. "" when nothing in the list qualifies.
    newest: str = ""


@dataclass
class _Slot:
    """One backend's cached list, and the lock that lets one thread fetch it."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    listing: _Listing | None = None
    fetched_at: float = 0.0
    error: str = ""
    # When to stop answering from memory after a failure; 0 when there is none.
    retry_at: float = 0.0
    # Counts finished fetches, good or bad. A thread that waited on the lock
    # compares it to see whether somebody just did the work for it.
    attempts: int = 0


# -- fetching: one function per provider -----------------------------------

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _unique(models: list[dict]) -> list[dict]:
    """In the provider's order, each id once."""
    seen: dict[str, dict] = {}
    for model in models:
        seen.setdefault(model["id"], model)
    return list(seen.values())


def _fetch_antigravity() -> _Listing:
    if not shutil.which("agy"):
        raise _NotSetUp(
            "The `agy` CLI is not on PATH. Install the Antigravity CLI and run "
            "`agy` once to sign in."
        )
    try:
        completed = subprocess.run(
            ["agy", "models"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            # A signed-out CLI may ask a question. Nobody is there to answer.
            stdin=subprocess.DEVNULL,
            timeout=AGY_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise CatalogError(
            f"`agy models` did not answer within {AGY_TIMEOUT}s. Run `agy` "
            "yourself to check it is signed in."
        ) from exc
    except OSError as exc:
        raise CatalogError(f"Could not run the agy CLI: {exc}") from exc

    if completed.returncode != 0:
        # The progress spinner shares stderr with the real message.
        noise = _ANSI.sub("", f"{completed.stderr or ''}\n{completed.stdout or ''}")
        lines = [
            line.strip() for line in noise.splitlines()
            if line.strip() and "Fetching available models" not in line
        ]
        detail = " ".join(lines)[:300] or "no output. Run `agy` to check it is signed in"
        raise CatalogError(f"`agy models` exited {completed.returncode}: {detail}")

    models = []
    for line in _ANSI.sub("", completed.stdout or "").splitlines():
        model_id, tab, label = line.partition("\t")
        model_id = model_id.strip()
        # Progress text has no tab, and an id never contains a space.
        if not tab or not model_id or re.search(r"\s", model_id):
            continue
        models.append({"id": model_id, "label": label.strip() or model_id})
    return _Listing(_unique(models))


_CLAUDE_COMMAND = (
    "-p", "--input-format", "stream-json", "--output-format", "stream-json",
    "--verbose",
    # No MCP servers and no settings files, so no hooks run for a mere list.
    "--strict-mcp-config", "--setting-sources", "",
)
_CLAUDE_REQUEST_ID = "jobpipe-models"


def _fetch_claude_cli() -> _Listing:
    """Ask the Claude CLI for its models over its stream-json control protocol.

    An `initialize` request is answered before any prompt is sent, so this
    makes no model call and uses no quota. The protocol is the CLI's private
    one and may change in any release: every field is checked, and anything
    unexpected is a CatalogError, which the caller turns into the aliases.

    The same answer carries the user's account details. Only `models` is read
    from it, and no error here quotes what the CLI said.
    """
    binary = shutil.which("claude")
    if not binary:
        raise _NotSetUp(
            "The `claude` CLI is not on PATH. Install Claude Code and run "
            "`claude` once to sign in."
        )
    request = json.dumps({
        "type": "control_request",
        "request_id": _CLAUDE_REQUEST_ID,
        "request": {"subtype": "initialize"},
    })
    # An empty directory: started in a project, the CLI would load that
    # project's CLAUDE.md and settings.
    with tempfile.TemporaryDirectory(
        prefix="jobpipe-", ignore_cleanup_errors=True
    ) as neutral:
        answer = _ask_claude([binary, *_CLAUDE_COMMAND], request, neutral)

    response = answer.get("response")
    models = response.get("models") if isinstance(response, dict) else None
    if answer.get("subtype") != "success" or not isinstance(models, list):
        raise CatalogError(
            "The claude CLI did not list its models in a form this version "
            "of jobpipe understands."
        )
    listed = [entry for entry in map(_claude_entry, models) if entry]
    if not listed:
        raise CatalogError("The claude CLI listed no models.")
    return _Listing(_unique(listed))


def _ask_claude(command: list[str], request: str, cwd: str) -> dict:
    """Send one control request; return the `response` object that answers it."""
    try:
        process = subprocess.Popen(
            command, cwd=cwd, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            # Its own process group, so that a stuck CLI can be ended together
            # with whatever it started.
            start_new_session=True,
        )
    except OSError as exc:
        raise CatalogError(f"Could not run the claude CLI ({type(exc).__name__}).") from exc

    lines: queue.Queue[str | None] = queue.Queue()

    def read() -> None:
        # In a thread because a pipe cannot be read with a timeout on every
        # platform. It owns the pipe, so it is also the one to close it.
        with process.stdout as stdout:
            for line in stdout:
                lines.put(line)
        lines.put(None)

    threading.Thread(target=read, daemon=True).start()
    deadline = time.monotonic() + CLAUDE_TIMEOUT
    answer, timed_out = None, True
    try:
        # A CLI that has already quit breaks the pipe; the read then says so.
        with contextlib.suppress(OSError):
            process.stdin.write(request + "\n")
            process.stdin.flush()
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                line = lines.get(timeout=remaining)
            except queue.Empty:
                break
            if line is None:
                timed_out = False
                break
            answer = _control_answer(line)
            if answer is not None:
                timed_out = False
                break
    finally:
        _end(process, 0 if timed_out else CLAUDE_EXIT_GRACE)

    if answer is not None:
        return answer
    if timed_out:
        raise CatalogError(
            f"The claude CLI did not list its models within {CLAUDE_TIMEOUT}s."
        )
    raise CatalogError(
        f"The claude CLI exited {process.returncode} without listing its models. "
        "It may be too old (run `claude update`) or not signed in."
    )


def _control_answer(line: str) -> dict | None:
    """The answer to our request, or None for any other line of output."""
    try:
        message = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(message, dict) or message.get("type") != "control_response":
        return None
    response = message.get("response")
    if not isinstance(response, dict) or response.get("request_id") != _CLAUDE_REQUEST_ID:
        return None
    return response


def _end(process: subprocess.Popen, grace: float) -> None:
    """Close stdin, which ends the CLI, and reap it; kill it if it lingers."""
    with contextlib.suppress(OSError):
        process.stdin.close()
    try:
        process.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        if hasattr(os, "killpg"):
            # Not reaped yet, so the pid is still this process's own.
            with contextlib.suppress(OSError):
                os.killpg(process.pid, signal.SIGKILL)
        process.kill()
        process.wait()


def _claude_entry(record) -> dict | None:
    """One dropdown entry from the CLI's record, or None to leave it out."""
    if not isinstance(record, dict):
        return None
    value = record.get("value")
    # `value` is handed back to the CLI as the argument of --model.
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9]\S*", value):
        return None
    if value == "default":
        return None                  # what "auto" already means here

    def text(key: str) -> str:
        found = record.get(key)
        return found.strip() if isinstance(found, str) else ""

    name = text("displayName") or value
    # An alias carries no version ("opus", "opus[1m]"); a pinned id does.
    if not re.search(r"\d", value.partition("[")[0]):
        if not re.search(r"\d", name):
            name = text("resolvedModel") or name
        label = f"{name} ({value}, always the newest)"
    else:
        label = value if name == value else f"{name} ({value})"
    return {"id": value, "label": label}


def _timestamp(value) -> float:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return 0.0
    if not isinstance(value, datetime):
        return 0.0
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp()


def _numbers(model_id: str) -> tuple[int, ...]:
    """The version in an id, as numbers: 10 is newer than 9, "10" < "9" is not.

    An eight-digit group is a release date, not a version.
    """
    return tuple(int(n) for n in re.findall(r"\d+", model_id) if len(n) < 8)


def _newest_opus(records: list) -> str:
    # The API says which line a model belongs to and asks clients not to read
    # it out of the id. The id is only used against a server too old to say.
    if any(getattr(m, "line", None) for m in records):
        opus = [m for m in records if getattr(m, "line", None) == "opus"]
    else:
        opus = [m for m in records if "opus" in m.id.lower().split("-")]
    opus = [m for m in opus if getattr(m, "lifecycle", None) != "deprecated"]
    if not opus:
        return ""
    # Sorting by id first settles models that tie on date and version, so the
    # pick does not depend on the order the API happened to answer in.
    opus.sort(key=lambda m: m.id)
    return max(
        opus, key=lambda m: (_timestamp(getattr(m, "created_at", None)), _numbers(m.id))
    ).id


def _fetch_api() -> _Listing:
    key = env_key("ANTHROPIC_API_KEY")
    if not key:
        raise _NotSetUp("ANTHROPIC_API_KEY is not set.")
    try:
        import anthropic
    except ImportError as exc:
        raise CatalogError("The `anthropic` package is not installed.") from exc

    try:
        client = anthropic.Anthropic(api_key=key, timeout=HTTP_TIMEOUT, max_retries=1)
        # Each step of iter_pages fetches the next page.
        pages = client.models.list(limit=1000).iter_pages()
        records = [
            record for page in itertools.islice(pages, MAX_PAGES) for record in page.data
        ]
    except anthropic.AuthenticationError as exc:
        raise CatalogError("Anthropic refused ANTHROPIC_API_KEY.") from exc
    except anthropic.APIConnectionError as exc:
        raise CatalogError("Could not reach the Anthropic API.") from exc
    except anthropic.APIError as exc:
        raise CatalogError(
            f"The Anthropic API returned an error: {redact(str(exc), key)[:300]}"
        ) from exc

    records = [m for m in records if getattr(m, "lifecycle", None) != "retired"]
    models = []
    for record in records:
        label = getattr(record, "display_name", "") or record.id
        if getattr(record, "lifecycle", None) == "deprecated":
            label += " (deprecated)"
        models.append({"id": record.id, "label": label})
    return _Listing(_unique(models), _newest_opus(records))


# An allowlist, not a list of words to avoid: image, tts, live, lite, preview
# and whatever Google invents next all put something extra in the name. Only
# the plain name, or the plain name with a pinned revision (-001), is the
# stable text model.
_STABLE_FLASH = re.compile(r"gemini-(\d+(?:\.\d+)*)-flash(?:-(\d{3}))?")


def _newest_flash(ids: list[str]) -> str:
    best: tuple | None = None
    newest = ""
    for model_id in sorted(ids):
        match = _STABLE_FLASH.fullmatch(model_id)
        if not match:
            continue
        version = [int(part) for part in match[1].split(".")]
        while len(version) > 1 and version[-1] == 0:
            version.pop()            # 3.0 and 3 are the same version
        # At one version the plain name wins: it follows Google's own choice
        # of revision, where a pinned one is retired on its own schedule.
        rank = (version, match[2] is None, int(match[2] or 0))
        if best is None or rank > best:
            best, newest = rank, model_id
    return newest


def _fetch_gemini() -> _Listing:
    """Every Gemini model that supports generateContent.

    That includes image, speech and audio models. The API has no field for
    what a model puts out, only names that hint at it, and hiding a usable
    model on a guess is worse than listing one too many. "auto" never picks
    them.
    """
    import requests

    key = env_key("GEMINI_API_KEY", "GOOGLE_API_KEY")
    if not key:
        raise _NotSetUp("GEMINI_API_KEY is not set.")

    models: list[dict] = []
    params: dict = {"pageSize": 1000}
    for _ in range(MAX_PAGES):
        try:
            response = requests.get(
                GEMINI_MODELS_URL,
                params=params,
                # In a header, never the URL: URLs end up in logs and errors.
                headers={"x-goog-api-key": key},
                timeout=HTTP_TIMEOUT,
                # requests would forward this header to wherever it was sent.
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            # Only the kind of failure. The text of an invalid-header error
            # quotes the header, which is the key.
            raise CatalogError(
                f"Could not reach the Gemini API ({type(exc).__name__})."
            ) from None
        if response.status_code != 200:
            raise CatalogError(
                f"The Gemini API returned {response.status_code}: "
                f"{redact(_google_message(response), key)[:300]}"
            )
        try:
            page = response.json()
            entries = page.get("models") or []
            token = page.get("nextPageToken") or ""
            for entry in entries:
                if "generateContent" not in (entry.get("supportedGenerationMethods") or []):
                    continue
                model_id = str(entry.get("name") or "").removeprefix("models/").strip()
                if not model_id:
                    continue
                models.append(
                    {"id": model_id, "label": entry.get("displayName") or model_id}
                )
        except (ValueError, KeyError, AttributeError, TypeError) as exc:
            raise CatalogError("The Gemini API returned an unexpected shape.") from exc
        if not token:
            break
        params = {"pageSize": 1000, "pageToken": token}

    models = _unique(models)
    return _Listing(models, _newest_flash([m["id"] for m in models]))


def _google_message(response) -> str:
    """Google's own sentence out of its error JSON, or the raw body."""
    try:
        return str(response.json()["error"]["message"])
    except (ValueError, KeyError, TypeError):
        return response.text or ""


_FETCHERS = {
    "claude-cli": _fetch_claude_cli,
    "antigravity": _fetch_antigravity,
    "api": _fetch_api,
    "gemini": _fetch_gemini,
}


# -- the cache -------------------------------------------------------------

_slots = {name: _Slot() for name in _FETCHERS}


def _clear_cache() -> None:
    """Forget every list. For tests."""
    for name in _FETCHERS:
        _slots[name] = _Slot()


def _load(backend: str, refresh: bool = False) -> tuple[_Listing | None, str, str]:
    """(listing, source, error) for a backend that has a live list.

    One lock per backend, held across the fetch: threads that arrive together
    start one `agy` between them, and a slow provider holds up nobody who
    asked about another. Those who waited take the result of the fetch they
    waited for, failure included, rather than queueing up to fail in turn.
    For a short while after a failure nobody tries again unless asked to.
    """
    slot = _slots[backend]
    seen = slot.attempts
    with slot.lock:
        waited = slot.attempts != seen
        fresh = (
            slot.listing is not None
            and time.monotonic() - slot.fetched_at < CACHE_SECONDS
        )
        cooling = time.monotonic() < slot.retry_at
        if not waited and (refresh or not (fresh or cooling)):
            error, pause = "", COOLDOWN_SECONDS
            try:
                listing = _FETCHERS[backend]()
                if not listing.models:
                    raise CatalogError("The provider returned an empty model list.")
            except CatalogError as exc:
                error = str(exc)
                if isinstance(exc, _NotSetUp):
                    pause = 0
            except Exception as exc:  # noqa: BLE001 - a list is never worth a crash
                # The type alone: an unforeseen exception may quote a key.
                error = f"Could not read the model list ({type(exc).__name__})."
            slot.attempts += 1
            slot.error = error
            slot.retry_at = time.monotonic() + pause if error else 0.0
            if not error:
                slot.listing, slot.fetched_at = listing, time.monotonic()
                return listing, "live", ""
            log.warning("model list for %s: %s", backend, error)
        elif fresh and not waited:
            return slot.listing, "cache", ""

        # An older good list beats none, as long as it says it is old.
        source = "cache" if slot.listing else "unavailable"
        return slot.listing, source, slot.error


# -- public ----------------------------------------------------------------

def list_models(backend: str, *, refresh: bool = False) -> dict:
    """The models a backend offers, for a dropdown. Never raises.

    Returns {"backend", "models": [{"id", "label"}], "source", "error"}.
    `source` is "live", "cache", "aliases" or "unavailable"; `error` is a
    sentence for the user, "" when all is well. An error can come with
    models: the last good list, or the aliases, still work.
    """
    name = canonical_backend(backend)

    if name not in _FETCHERS:
        return _result(name, [], "unavailable", f"Unknown backend {name!r}.")
    listing, source, error = _load(name, refresh)
    if listing is None and name == "claude-cli":
        models = [{"id": alias, "label": label} for alias, label in CLI_ALIASES]
        # The CLI takes full ids too, and the API can name those.
        if env_key("ANTHROPIC_API_KEY"):
            api, _, _ = _load("api", refresh)
            models += api.models if api else []
        return _result(name, models, "aliases", error)
    return _result(name, listing.models if listing else [], source, error)


def _result(backend: str, models: list[dict], source: str, error: str) -> dict:
    # Copies: a caller that edits its list must not edit the cache.
    return {
        "backend": backend,
        "models": [dict(m) for m in models],
        "source": source,
        "error": error,
    }


def resolve(backend: str, model: str | None) -> str:
    """The concrete model id to use, or "" to let the CLI pick its own.

    An explicit id passes through, less any whitespace around it. "auto" (or nothing) is the CLI's
    own default on the two CLI backends, the newest Opus on the Anthropic API
    and the newest stable Flash on Gemini. If those lists cannot be read this
    raises rather than guessing: a fallback id in the code is exactly the
    thing that goes stale.
    """
    model = (model or "").strip()
    if model and model.lower() != AUTO:
        return model
    name = canonical_backend(backend)
    if name in {"claude-cli", "antigravity"}:
        return ""
    if name not in _FETCHERS:
        raise LLMError(f"unknown backend {name!r}")

    listing, _, error = _load(name)
    if listing and listing.newest:
        return listing.newest
    reason = error or "No suitable model is in the provider's list."
    raise LLMError(
        f"Could not choose a model automatically. {reason} Fix that, or pick a "
        f"model explicitly in Settings (`{MODEL_KEYS[name]}` in config.yaml)."
    )
