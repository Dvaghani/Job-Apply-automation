"""Scraping services reached over MCP: Apify, or your own server.

The other sources read feeds built for reading. This one is for the boards
and career pages that have none: a scraping service fetches the page, and the
Model Context Protocol is the one interface that fits all of them, so a single
module covers every provider.

Checked against the providers' own documentation and source:

- Apify: https://mcp.apify.com, `Authorization: Bearer <token>`, tool
  `apify--web-fetch`. Its arguments are an HTTP request to the Actor
  (`method`, `path`, `query`), not the Actor's own input, and the page comes
  back as a JSON *string* in `body`.
    https://docs.apify.com/platform/integrations/mcp
    https://github.com/apify/apify-mcp-server#readme
  Any other Actor can be used by naming it in the address
  (`https://mcp.apify.com/?tools=user/actor`). Its tool is `user--actor`, and it
  answers with a run to wait for, not with rows; see `_run_rows`.

Only Streamable HTTP is offered. MCP's other transport launches a local
command, and a settings page that can do that is remote code execution
waiting to happen.

Three things here cannot be taken on trust. The token must stay out of every
log line and error. What comes back is text a stranger wrote. And a model
reading that text can make up a link, so a job is kept only when its link is
really on the page.
"""

from __future__ import annotations

import hashlib
import html
import ipaddress
import json
import logging
import os
import re
import time
import traceback
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context, ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit

from .. import __version__
from ..config import is_on
from ..models import Job, board_from_url, board_name, clean_text as _clean, strip_html
from .base import USER_AGENT, SourceError

log = logging.getLogger(__name__)

PLACEHOLDER = "{target}"
DEFAULT_ARGUMENTS = '{"url": "{target}"}'

# What the settings page offers. `arguments` is JSON text because that is what
# a person edits; `{target}` stands for one entry of `targets`.
PROVIDERS: dict[str, dict[str, str]] = {
    "apify": {
        "label": "Apify",
        "url": "https://mcp.apify.com",
        "env": "APIFY_TOKEN",
        "tool": "apify--web-fetch",
        "arguments": (
            '{"method": "GET", "path": "/", '
            '"query": {"url": "{target}", "formats": ["markdown"]}}'
        ),
        "docs": "https://docs.apify.com/platform/integrations/mcp",
    },
    "custom": {
        "label": "Custom MCP server",
        "url": "",
        "env": "JOBPIPE_MCP_TOKEN",
        "tool": "",
        "arguments": DEFAULT_ARGUMENTS,
        "docs": "https://modelcontextprotocol.io/",
    },
}

CONNECT_TIMEOUT = 15
LIST_TIMEOUT = 30
# A scrape through a real browser and an anti-bot proxy is slow: Apify's
# fetcher allows itself 120s. Ours has to outlast that, or the credits are spent and the answer is thrown away.
CALL_TIMEOUT = 180
# An Apify Actor outlasts the call that starts it: the call answers after half
# a minute with a run id, and the rows are read separately once it is done.
RUN_TIMEOUT = 600
RUN_POLL_SECONDS = 45          # the most get-actor-run accepts
RUN_PAGE = 20
RUN_DONE = {"SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"}

# Not a setting. How much to fetch is the scraper's own input, where it also
# decides the bill; a second limit here only threw away rows already paid for.
# This one is for a server that never stops sending.
MAX_RUN_ROWS = 10_000
MAX_TOOL_PAGES = 20
# The SDK stops at 1 MiB per event, which a large careers page exceeds.
MAX_EVENT_BYTES = 16 * 1024 * 1024
# One model call's worth of page. The CLI backends pass the prompt as a command
# line argument, and the operating system limits how long one may be.
CHUNK_CHARS = 24_000
CHUNK_OVERLAP = 500
MAX_CHUNKS = 6

Extractor = Callable[[str], "list[dict]"]


class StopSource(SourceError):
    """This failure will repeat for every target, so do not pay to find out."""


# --- configuration --------------------------------------------------------


@dataclass(frozen=True)
class _Server:
    provider: str
    # Neither may show up in a repr: the token is a credential, and people
    # paste URLs that carry one in the query or the path.
    url: str = field(repr=False)
    token: str = field(repr=False)

    @property
    def name(self) -> str:
        """What to call it in a message: the host, and nothing after it."""
        return urlsplit(self.url).hostname or "the MCP server"

    def redact(self, text: Any) -> str:
        """Remove the credentials from text someone else wrote."""
        out = str(text)
        if self.url:
            out = out.replace(self.url, self.name)
        parts = urlsplit(self.url)
        token = self.token.strip()
        secrets = {token, quote(token, safe=""), parts.query}
        # Short values are settings ("tools=docs"), not keys, and replacing
        # them everywhere would only garble the message.
        # Apify's `tools` names the Actor to load, which is no secret at all.
        secrets |= {v for k, v in parse_qsl(parts.query) if len(v) >= 8 and k != "tools"}
        secrets |= {quote(v, safe="") for v in secrets}
        for secret in sorted(filter(None, secrets), key=len, reverse=True):
            out = out.replace(secret, "[redacted]")
        return out


@dataclass(frozen=True)
class _Plan:
    tool: str
    arguments: dict
    # None is the single call of a tool whose arguments name no target.
    targets: list[str | None]


def is_enabled(block: dict | None) -> bool:
    """Whether to use this source. The one answer for ingest, doctor and settings.

    A block with no `enabled:` key is on, like every other source. A key that
    is there but left empty is off: each call costs money, so an unfinished
    line must not start any.
    """
    return bool(block) and is_on(block.get("enabled", True))


def _provider(block: dict) -> tuple[str, dict[str, str]]:
    name = str(block.get("provider") or "custom").strip().lower()
    if name not in PROVIDERS:
        raise SourceError(
            f"unknown provider {name!r} — use one of {', '.join(PROVIDERS)}"
        )
    return name, PROVIDERS[name]


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check_url(url: str) -> None:
    """Refuse an address the token should not be sent to.

    None of these messages quote the URL: it may have a key in it.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        parts.port  # noqa: B018 - parsing it is what raises on a bad port
    except ValueError:
        raise SourceError("the server URL is not a valid address") from None
    if parts.scheme not in {"http", "https"} or not host:
        raise SourceError("the server URL must start with https://")
    if parts.username or parts.password:
        raise SourceError(
            "the server URL contains a login — put the credential in `token:` instead"
        )
    if parts.scheme == "http" and not _is_loopback(host):
        raise SourceError(
            f"refusing http:// for {host}: the token would travel unencrypted. "
            "Use https:// (plain http is allowed for localhost only)"
        )


def _server(block: dict) -> _Server:
    name, provider = _provider(block)
    url = str(block.get("url") or "").strip() or provider["url"]
    if not url:
        raise SourceError("a custom MCP server needs a `url:`")
    _check_url(url)

    token = str(block.get("token") or "").strip()
    hosted = urlsplit(provider["url"]).hostname
    at_provider = hosted is not None and urlsplit(url).hostname == hosted
    if not token and (name == "custom" or at_provider):
        # A provider's key from the environment goes to that provider only.
        # With another address in `url:`, sending it would hand the key to
        # whoever runs that address.
        token = os.environ.get(provider["env"], "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if any(not 33 <= ord(char) <= 126 for char in token):
        raise SourceError("the token contains spaces or characters no token has")
    # Both providers also accept the key in the query, so a URL with one will do.
    if not token and name != "custom" and not urlsplit(url).query:
        hint = f"set `token:` or {provider['env']}"
        if not at_provider:
            hint = f"set `token:` ({provider['env']} is only sent to {hosted})"
        raise SourceError(f"no token for {provider['label']} — {hint}")
    return _Server(provider=name, url=url, token=token)


def redact(block: dict, text: Any) -> str:
    """Remove a block's credentials from `text`, however broken the block is.

    For errors nobody planned for, which may come from a block that `_server`
    would refuse.
    """
    provider = PROVIDERS.get(str(block.get("provider") or "custom").strip().lower(), {})
    out = str(text)
    url = str(block.get("url") or "").strip()
    for raw_token in (block.get("token"), os.environ.get(provider.get("env", ""))):
        token = str(raw_token or "").strip()
        try:
            out = _Server("", url, token).redact(out)
        except ValueError:  # not parseable as an address
            if url:
                out = out.replace(url, "[redacted]")
            if token:
                out = out.replace(token, "[redacted]")
    return out


def _arguments(value: Any, default: str) -> dict:
    if value is None or (isinstance(value, str) and not value.strip()):
        value = default
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise SourceError(f"`arguments:` is not valid JSON: {exc}") from None
    if not isinstance(value, dict):
        raise SourceError('`arguments:` must be a JSON object, like {"url": "{target}"}')
    return value


def _substitute(value: Any, target: str) -> Any:
    """Fill in the target after parsing, so no character in it can break the JSON."""
    if isinstance(value, str):
        return value.replace(PLACEHOLDER, target)
    if isinstance(value, dict):
        return {key: _substitute(item, target) for key, item in value.items()}
    if isinstance(value, list):
        return [_substitute(item, target) for item in value]
    return value


def _plan(block: dict) -> _Plan:
    _, provider = _provider(block)
    tool = str(block.get("tool") or "").strip() or provider["tool"]
    if not tool:
        raise SourceError("no `tool:` chosen — nothing was fetched")
    # A provider's default arguments fit its default tool and no other.
    default = provider["arguments"] if tool == provider["tool"] else DEFAULT_ARGUMENTS
    arguments = _arguments(block.get("arguments"), default)

    raw = block.get("targets") or []
    if isinstance(raw, str):
        raw = raw.splitlines()
    if not isinstance(raw, list):
        raise SourceError("`targets:` must be a list")
    targets: list[str | None] = [
        text
        for text in (_clean(str(item)).strip() for item in raw if item is not None)
        if text
    ]
    takes_target = _substitute(arguments, "") != arguments
    if takes_target and not targets:
        raise SourceError("enabled but `targets:` is empty — nothing was fetched")
    if targets and not takes_target:
        # Every call would be the same one, paid for once per target.
        raise SourceError(
            f"`targets:` is set but `arguments:` has no {PLACEHOLDER} to put them in"
        )
    return _Plan(tool, arguments, targets or [None])


def check_config(block: dict) -> str:
    """One line on what would be fetched, without any network.

    Raises SourceError with the same message `fetch` would give, so `doctor`
    and an ingest run cannot disagree about whether this is set up.
    """
    server, plan = _server(block), _plan(block)
    calls = "one call" if plan.targets == [None] else f"{len(plan.targets)} target(s)"
    return f"{PROVIDERS[server.provider]['label']} at {server.name}, {plan.tool}, {calls}"


# --- talking to the server ------------------------------------------------

_active: ContextVar[_Server | None] = ContextVar("jobpipe_mcp_server", default=None)


class _QuietLogs(logging.Filter):
    """Keep the token out of the SDK's own logging.

    The HTTP client logs every request with its full URL at INFO, which is
    the level the command line runs at, and the SDK logs whole messages at
    DEBUG. Below a warning nothing is kept; warnings are redacted. Outside a
    call from this module the filter does nothing.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        server = _active.get()
        if server is None:
            return True
        if record.levelno < logging.WARNING:
            return False
        record.msg, record.args = server.redact(record.getMessage()), None
        if record.exc_info:
            record.exc_text = server.redact(
                "".join(traceback.format_exception(*record.exc_info))
            )
            record.exc_info = None
        return True


_quiet_logs = _QuietLogs()


def _guard_logs() -> None:
    # A filter covers its own logger and not the children, so find them all.
    # Adding the same filter twice is a no-op.
    for name in list(logging.root.manager.loggerDict):
        if name.split(".")[0] in {"mcp", "client", "httpx2", "httpcore2"}:
            logging.getLogger(name).addFilter(_quiet_logs)


def _innermost(exc: BaseException) -> BaseException:
    """The real error inside the groups that the SDK's task groups wrap it in."""
    while getattr(exc, "exceptions", None):
        exc = exc.exceptions[0]
    return exc


def _short(text: Any, limit: int = 300) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[:limit].rstrip() + "…"


def _explain(exc: BaseException, server: _Server, status: int, seconds: float) -> SourceError:
    """Turn whatever went wrong into a message safe to show."""
    exc = _innermost(exc)
    if isinstance(exc, SourceError):
        return exc
    if status in {401, 403}:
        return StopSource(f"{server.name} refused the token (HTTP {status})")
    if isinstance(exc, TimeoutError):
        return SourceError(f"{server.name} did not answer within {seconds:g}s")
    if status == 404:
        return StopSource(f"{server.name} has no MCP server at that address (HTTP 404)")
    detail = _short(server.redact(exc)) or type(exc).__name__
    if status >= 400:
        detail = f"HTTP {status}: {detail}"
    return SourceError(f"{server.name} failed: {detail}")


def _call(server: _Server, work: Callable[[Any], Awaitable[Any]], seconds: float) -> Any:
    """Connect, run `work(client)` and disconnect, from synchronous code."""
    try:
        import anyio
        import httpx2
        from mcp import Client
        from mcp.client.streamable_http import streamable_http_client
        from mcp_types import Implementation
    except ImportError:
        raise StopSource(
            "the `mcp` package (version 2) is not installed — run `pip install -e .` again"
        ) from None

    last_status = 0

    async def note_status(response) -> None:
        # The SDK reduces a refused request to "Server returned an error
        # response"; the status is what tells a bad token from an outage.
        # Only messages count: servers that do not push anything answer the
        # SDK's GET for a notification stream with a harmless 405.
        nonlocal last_status
        if response.request.method == "POST":
            last_status = response.status_code

    async def main() -> Any:
        headers = {"User-Agent": USER_AGENT}
        if server.token:
            headers["Authorization"] = f"Bearer {server.token}"
        # Around everything, including connecting and closing: a server that
        # accepts the connection and goes silent must not hang an ingest run.
        with anyio.fail_after(seconds):
            async with httpx2.AsyncClient(
                headers=headers,
                timeout=httpx2.Timeout(seconds, connect=min(CONNECT_TIMEOUT, seconds)),
                event_hooks={"response": [note_status]},
            ) as http:
                # The transport follows redirects within this origin only, so
                # the token cannot be bounced to another host.
                transport = streamable_http_client(
                    server.url, http_client=http, max_sse_event_size=MAX_EVENT_BYTES
                )
                async with Client(
                    transport,
                    client_info=Implementation(name="jobpipe", version=__version__),
                ) as client:
                    return await work(client)

    def run() -> Any:
        _active.set(server)
        return anyio.run(main)

    _guard_logs()
    try:
        # In its own thread because the caller may already be inside an event
        # loop (Playwright's sync API runs one), where starting a second fails.
        # An empty context, or the caller's loop would still be found in it.
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(Context().run, run).result()
    except Exception as exc:
        # `from None`: a chained traceback would print the original, URL and all.
        raise _explain(exc, server, last_status, seconds) from None


def test_connection(block: dict) -> dict:
    """Connect and list the server's tools. Calls none: calls cost credits."""
    server = _server(dict(block or {}))

    async def list_tools(client) -> list:
        tools: list = []
        cursor = None
        for _ in range(MAX_TOOL_PAGES):
            page = await client.list_tools(cursor=cursor)
            tools.extend(page.tools)
            cursor = page.next_cursor
            if not cursor:
                break
        return tools

    tools = _call(server, list_tools, LIST_TIMEOUT)
    return {
        "tools": [
            {
                "name": server.redact(tool.name or ""),
                "description": _short(server.redact(tool.description or ""), 500),
                "required": [
                    server.redact(str(n))
                    for n in (tool.input_schema or {}).get("required") or []
                ],
            }
            for tool in tools
        ]
    }


# pytest collects any imported name that starts with "test_".
test_connection.__test__ = False  # type: ignore[attr-defined]


def _payloads(result) -> list:
    """A tool result as decoded values: structured if there is any, else its text."""
    if result.structured_content:
        return [_decode(result.structured_content)]
    texts = []
    for block in result.content:
        # A plain text block, or a text file embedded as a resource.
        text = getattr(block, "text", None) or getattr(
            getattr(block, "resource", None), "text", None
        )
        if text:
            texts.append(_decode(text))
    return texts


def _call_tool(server: _Server, tool: str, arguments: dict) -> list:
    result = _call(server, lambda client: client.call_tool(tool, arguments), CALL_TIMEOUT)
    if result.is_error:
        said = " ".join(
            block.text for block in result.content if getattr(block, "text", None)
        )
        raise SourceError(f"{tool} failed: {_short(server.redact(said)) or 'no reason given'}")
    return _clean(_payloads(result))


def _actor_run(payloads: list) -> dict | None:
    """The Apify run in an answer, when the answer is a run and not its rows."""
    for payload in payloads:
        if isinstance(payload, dict) and payload.get("runId") and "storages" in payload:
            return payload
    return None


def _run_rows(server: _Server, run: dict) -> list:
    """Wait for an Actor run, then read all of its rows.

    The run is paid for from the moment it starts. So one that takes too long
    is stopped rather than left spending, and whatever a stopped or failed run
    did produce is still read.
    """
    run_id = str(run["runId"])
    deadline = time.monotonic() + RUN_TIMEOUT
    status = str(run.get("status") or "").upper()
    while status not in RUN_DONE and time.monotonic() < deadline:
        answer = _actor_run(_call_tool(
            server, "get-actor-run", {"runId": run_id, "waitSecs": RUN_POLL_SECONDS}
        ))
        if answer is None:
            raise SourceError(f"could not follow the Apify run {run_id}")
        run, status = answer, str(answer.get("status") or "").upper()
    if status not in RUN_DONE:
        try:
            _call_tool(server, "abort-actor-run", {"runId": run_id})
            status = f"stopped after {RUN_TIMEOUT // 60} minutes"
        except SourceError as exc:
            status = f"still running, and could not be stopped ({exc})"

    rows: list = []
    page = RUN_PAGE
    while len(rows) < MAX_RUN_ROWS:
        try:
            answers = _call_tool(server, "get-dataset-items", {
                "runId": run_id, "limit": page, "offset": len(rows),
            })
        except SourceError as exc:
            # A page has a size limit, and long descriptions reach it.
            if "response limit" in str(exc) and page > 1:
                page //= 2
                continue
            if not rows:
                raise
            log.warning("mcp: read only %d row(s) of run %s: %s", len(rows), run_id, exc)
            break
        items = next(
            (a["items"] for a in answers
             if isinstance(a, dict) and isinstance(a.get("items"), list)), [],
        )
        rows += items
        if len(items) < page:
            break

    if status != "SUCCEEDED":
        detail = _short(server.redact(run.get("statusMessage") or ""))
        problem = f"the Apify run {run_id} ended as {status}" + (f": {detail}" if detail else "")
        if not rows:
            raise SourceError(problem)
        log.warning("mcp: %s; keeping the %d row(s) it produced", problem, len(rows))
    return [{"items": rows}]


# --- reading what came back -----------------------------------------------

# Field names seen across scrapers, compared with case and punctuation
# removed, most specific first.
ALIASES = {
    "title": ("jobtitle", "positiontitle", "positionname", "jobname", "title", "position", "role"),
    "company": ("companyname", "company", "hiringorganization", "hiringcompany",
                "employername", "employer", "organizationname", "organization", "firma",
                # Who placed the ad: the employer itself, more often than not,
                # and named, which beats an address standing in for one.
                "advertisername", "advertiser"),
    # The job board a multi-board scraper found the posting on.
    "board": ("platform", "platformname", "jobboard", "board", "sitename", "portal"),
    "url": ("joburl", "joblink", "jobpostingurl", "hostedurl", "absoluteurl",
            "officialurl", "platformurl", "url", "link",
            "href", "applyurl", "applylink", "applicationurl"),
    "description": ("jobdescription", "descriptiontext", "descriptionhtml", "description",
                    "content", "text", "snippet", "summary"),
    "location": ("joblocation", "location", "locations", "city", "place"),
    "date": ("dateposted", "postedat", "posteddate", "publishedat", "publicationdate",
             "pubdate", "createdat", "date"),
    "id": ("jobid", "externalid", "id", "slug"),
    "remote": ("isremote", "remote"),
}
# A key only a job record would have. Without one, title + url + description is
# just as likely to be a web search result.
# (A wrapper around a list of jobs can have all of those too.)
JOB_KEYS = {"jobtitle", "positiontitle", "jobname", "joburl", "joblink", "jobpostingurl",
            "jobdescription", "joblocation", "jobid", "dateposted"}
# What a single posting states about itself and an employer's page does not.
POSTING_KEYS = JOB_KEYS | {"posteddate", "postedat", "employmenttype", "contracttype",
                           "jobtype", "validthrough"}
# Where a wrapper keeps its jobs. Anything else, `relatedJobs` or
# `moreFromThisCompany` say, is an aside to the job it sits in.
WRAPPER_KEYS = {"jobs", "results", "result", "items", "data", "postings", "positions",
                "openings", "openpositions", "openjobs", "vacancies", "listings", "joblistings",
                "jobpostings", "joblist", "hits", "edges", "node", "nodes"}
# Where a service says which address a redirected page ended up at.
FINAL_URL_KEYS = {"loadedurl", "finalurl", "resolvedurl", "effectiveurl", "responseurl"}
# Where a fetched page's text sits, best first.
TEXT_KEYS = ("markdown", "content", "text", "html", "body", "raw", "result", "data")
# An empty list under one of these means the search matched nothing.
LIST_KEYS = {"jobs", "results", "items", "postings", "positions", "data"}
STATUS_KEYS = {"statuscode", "httpstatuscode", "status"}
# About the page rather than on it. A page's own embedded metadata describes
# one thing, and mistaking that for the list would hide every other job.
ABOUT_PAGE = {"metadata", "fetch", "jsonld", "opengraph", "headers"}


def _key(name: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def _decode(value: Any, depth: int = 0) -> Any:
    """Unpack JSON that arrives as a string, which can happen more than once."""
    if depth > 8:
        return value
    if isinstance(value, str) and value.lstrip()[:1] in {"{", "["}:
        try:
            return _decode(json.loads(value), depth + 1)
        except (ValueError, RecursionError):
            return value
    if isinstance(value, dict):
        return {k: _decode(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_decode(v, depth + 1) for v in value]
    return value


def _text(value: Any) -> str:
    """A field as text. Schema.org nests names and addresses in objects."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return ", ".join(filter(None, (_text(item) for item in value)))
    if isinstance(value, dict):
        fields = {_key(k): v for k, v in value.items()}
        for name in ("name", "displayname", "raw", "addresslocality", "address", "city",
                     "locality", "text"):
            if text := _text(fields.get(name)):
                return text
    return ""


def _pick(record: dict, field_name: str) -> Any:
    fields = {_key(k): v for k, v in record.items()}
    for alias in ALIASES[field_name]:
        value = fields.get(alias)
        if value not in (None, "", [], {}):
            return value
    return None


def _is_job(record: dict) -> bool:
    # _text of a number is "", which matters: search results number their
    # rows in a field called `position`.
    if not _text(_pick(record, "title")):
        return False
    if _text(_pick(record, "company")):
        return True
    named = {_key(k) for k in record} & JOB_KEYS
    return bool(_text(_pick(record, "url")) and (named or _text(_pick(record, "location"))))


def _is_posting(record: dict) -> bool:
    """Whether a job-like record is surely one posting, not a list's heading.

    "Open positions" at Acme, with a link, has everything `_is_job` asks for.
    """
    named = {_key(k) for k, v in record.items() if v not in (None, "", [], {})}
    return bool(
        named & POSTING_KEYS
        or (_text(_pick(record, "description")) and _text(_pick(record, "location")))
    )


def _records(value: Any, company: str = "") -> list[dict]:
    """Every job-like record, however deep the service wrapped its results.

    `company` is the employer named by the wrapper, for jobs that name none.

    A job-like record that itself holds a list of jobs is ambiguous. Under a
    wrapper's key (`jobs`, `results`) the list is what was asked for and the
    outer record is its heading, unless that one is clearly a posting too, in
    which case both are kept: one extra row is cheaper than a lost job. Under
    any other key the list is an aside, and only the outer record counts.
    """
    if isinstance(value, list):
        return [record for item in value for record in _records(item, company)]
    if not isinstance(value, dict):
        return []
    own = _text(_pick(value, "company"))
    if company and not own:
        value, own = {**value, "company": company}, company
    is_job = _is_job(value)
    nested = []
    for key, item in value.items():
        if _key(key) in WRAPPER_KEYS:
            nested += _records(item, own)
        elif not is_job and _key(key) not in ABOUT_PAGE:
            nested += _records(item)
    if not is_job:
        return nested
    return [value, *nested] if not nested or _is_posting(value) else nested


def _base(value: Any, target: str | None) -> str | None:
    """The address relative links start from: where the page was really loaded.

    A careers page often redirects, and `role/5` means something else there.
    With several pages in one result no single address is right for all, so
    the target stands.
    """
    found: set[str] = set()

    def walk(item: Any, depth: int) -> None:
        if depth > 8:
            return
        if isinstance(item, list):
            for entry in item:
                walk(entry, depth + 1)
        elif isinstance(item, dict):
            for key, entry in item.items():
                if _key(key) in FINAL_URL_KEYS and isinstance(entry, str):
                    found.add(_link(entry, None))
                else:
                    walk(entry, depth + 1)

    walk(value, 0)
    found.discard("")
    return found.pop() if len(found) == 1 else target


def _page_text(value: Any) -> str:
    """The readable part of a result that is a page rather than records."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list) and any(isinstance(item, (dict, list, str)) for item in value):
        return "\n\n".join(filter(None, (_page_text(item) for item in value)))
    if isinstance(value, dict):
        fields = {_key(k): v for k, v in value.items()}
        for name in TEXT_KEYS:
            if name in fields:
                text = _page_text(fields[name])
                if text:
                    # Crawlers return one item per page with its address
                    # beside the text, and that address is the job's link.
                    url = fields.get("url")
                    return f"Page: {url}\n\n{text}" if isinstance(url, str) and url else text
        if any(name in fields for name in TEXT_KEYS):
            return ""
    return json.dumps(value, ensure_ascii=False) if value else ""


def _found_nothing(value: Any) -> bool:
    """Whether a result is an empty answer rather than one we cannot read."""
    if isinstance(value, dict):
        # An empty side list next to the text of a page does not make it empty.
        has_text = any(_key(k) in TEXT_KEYS and _text(v) for k, v in value.items())
        return not has_text and any(
            _key(k) in LIST_KEYS and v == [] for k, v in value.items()
        )
    return value == []


def _page_status(value: Any) -> int:
    """The worst HTTP status the service reports for the page it fetched."""
    if not isinstance(value, dict):
        return 0
    worst = 0
    for key, item in value.items():
        if _key(key) in STATUS_KEYS and isinstance(item, int) and not isinstance(item, bool):
            worst = max(worst, item)
        elif _key(key) in {"fetch", "body", "result", "data"}:
            worst = max(worst, _page_status(item))
    return worst if 400 <= worst <= 599 else 0


def _posted_at(value: Any) -> str | None:
    """ISO 8601, or nothing. "3 days ago" is not a date worth guessing at."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        seconds = value / 1000 if value > 1e11 else value
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat(timespec="seconds")
        except (ValueError, OSError, OverflowError):
            return None
    text = _text(value)
    for parse in (
        lambda: datetime.fromisoformat(text.replace("Z", "+00:00")),
        lambda: datetime.strptime(text, "%d.%m.%Y"),
    ):
        try:
            return parse().isoformat(timespec="seconds")
        except ValueError:
            continue
    return None


def _link(url: str, target: str | None) -> str:
    """An absolute http(s) link, or "" for anything that is not one."""
    url = html.unescape(url.strip())
    try:
        if target and target.lower().startswith(("http://", "https://")):
            url = urljoin(target, url)
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return ""
    if parts.scheme not in {"http", "https"} or not host or re.search(r"\s", url):
        return ""
    return parts._replace(netloc=parts.netloc.lower(), path=parts.path or "/").geturl()


# Lookaheads, so two links with nothing between them are both found even when
# the first reading runs on into the second.
_ABSOLUTE = re.compile(r"(?=(https?://[^\s\"'<>\\]+))", re.I)
_MARKDOWN = re.compile(r"(?=\]\(\s*<?([^\s>]+))")
_ATTRIBUTE = re.compile(r"""\b(?:href|url|link)["']?\s*[=:]\s*["']([^"']+)["']""", re.I)
_BARE_PATH = re.compile(r"(?<!\S)(/[^\s\"'<>\\]+)")


def _links_on(page: str, target: str | None) -> set[str]:
    """Every link on the page, resolved the way a browser would.

    Whole links are collected rather than searching the text for the model's
    answer: `https://x.example/jobs/1` is found inside `.../jobs/12` and is a
    different, possibly non-existent, job.
    """
    links = set()
    for pattern in (_ABSOLUTE, _MARKDOWN, _ATTRIBUTE, _BARE_PATH):
        for raw in pattern.findall(page):
            # Prose and Markdown leave punctuation stuck to a link, but a
            # bracket can also belong to it. Accept each reading.
            forms = {raw, re.split(r"[)\]]", raw, maxsplit=1)[0]}
            while raw and raw[-1] in ").,;:!?]*_`|":
                raw = raw[:-1]
                forms.add(raw)
            links |= {_link(form, target) for form in forms if form}
    links.discard("")
    return links


# Application systems that host many employers under one address, with the
# employer first in the path.
TENANT_IN_PATH = {
    "jobs.lever.co", "jobs.eu.lever.co", "boards.greenhouse.io", "boards.eu.greenhouse.io",
    "job-boards.greenhouse.io", "job-boards.eu.greenhouse.io", "jobs.ashbyhq.com",
    "jobs.smartrecruiters.com", "careers.smartrecruiters.com", "apply.workable.com",
    "jobs.jobvite.com",
}
# And those that give each employer a subdomain.
TENANT_IN_HOST = (
    ".recruitee.com", ".personio.de", ".personio.com", ".myworkdayjobs.com", ".bamboohr.com",
    ".teamtailor.com", ".breezy.hr", ".softgarden.io", ".icims.com", ".workable.com",
)
CAREERS_HOST = re.compile(r"^(careers?|karriere)\..+\.")
TRACKING = re.compile(r"^(utm_.*|ref.*|src|source|trk.*|tracking.*|gclid|fbclid|gh_src|lever-.*)$", re.I)
# `tailor` names a folder after the first 60 characters of the company.
LABEL_LENGTH = 60


def _unnamed_company(url: str) -> str:
    """Stands in for an employer the posting does not name.

    Jobs are deduplicated on company and title, so a plain "unknown" would
    merge every unnamed employer's "Software Engineer" into one. The link
    tells them apart, reduced to the part that identifies the employer where
    that is known, and otherwise whole: on a general job board two links may
    be two employers, and showing one job twice is better than losing one.

    "unknown" stays in front because this is read by people and put in
    prompts, and an address is not a company name anyone has confirmed.
    """
    parts = urlsplit(url)
    host = (parts.hostname or "").removeprefix("www.")
    segments = [segment for segment in parts.path.split("/") if segment]
    if host in TENANT_IN_PATH and segments:
        where = f"{host}/{segments[0]}"
    elif host.endswith(TENANT_IN_HOST) or CAREERS_HOST.match(host):
        where = host
    else:
        where = "/".join([host, *segments])
        # Paths like /v2/jobs?id=1 carry digits in the version segment while
        # the query still identifies the posting, so drop tracking only.
        query = urlencode([p for p in parse_qsl(parts.query) if not TRACKING.match(p[0])])
        where += f"?{query}" if query else ""
        where += f"#{parts.fragment}" if parts.fragment else ""
    label = f"unknown ({where})"
    if len(label) > LABEL_LENGTH:
        digest = hashlib.sha256(where.encode("utf-8")).hexdigest()[:8]
        label = f"{label[:LABEL_LENGTH - 11]}… {digest})"
    return label


def _job(record: dict, target: str | None) -> Job | None:
    record = _clean(record)
    target = _base(record, target)
    title = strip_html(_text(_pick(record, "title")))
    url = _link(_text(_pick(record, "url")), target)
    if not title or not url:
        return None
    identifier = _pick(record, "id")
    company = strip_html(_text(_pick(record, "company")))
    if not company:
        # Names only, never values: enough to see where a scraper keeps it.
        log.info("mcp: no company in a row from %s; its fields: %s",
                 urlsplit(url).hostname, ", ".join(sorted(map(str, record))[:40]))
    return Job(
        source="mcp",
        source_id=str(identifier) if isinstance(identifier, (str, int)) else url,
        company=company or _unnamed_company(url),
        board=_board(record, url),
        title=title,
        url=url,
        location=strip_html(_text(_pick(record, "location"))),
        description=strip_html(_text(_pick(record, "description"))),
        remote=_pick(record, "remote") is True,
        posted_at=_posted_at(_pick(record, "date")),
        raw=record,
    )


def _board(record: dict, url: str) -> str:
    """The board the scraper names, else the one its links point to."""
    named = strip_html(_text(_pick(record, "board")))
    if named and len(named) <= 40:
        return board_name(named)
    for field_name in ("platformurl", "url", "joburl", "link"):
        value = {_key(k): v for k, v in record.items()}.get(field_name)
        if isinstance(value, str) and (board := board_from_url(value)):
            return board
    return board_from_url(url)


def _chunks(page: str) -> list[str]:
    """Split at line ends, overlapping so a posting on the cut survives whole."""
    chunks = []
    start = 0
    while start < len(page):
        end = start + CHUNK_CHARS
        if end < len(page):
            newline = page.rfind("\n", start + CHUNK_CHARS // 2, end)
            end = newline if newline != -1 else end
        chunks.append(page[start:end])
        if end >= len(page):
            break
        start = end - CHUNK_OVERLAP
    return chunks


def _extracted(
    page: str, target: str | None, extract: Extractor
) -> tuple[list[Job], SourceError | None]:
    """Have the model read the page, then keep only what the page backs up.

    Returns what was read together with what went wrong, rather than raising:
    the page is paid for, so a failure halfway must not discard the first half.
    """
    links = _links_on(page, target)
    chunks = _chunks(page)
    if len(chunks) > MAX_CHUNKS:
        log.warning("mcp: page is very long, reading the first %d characters only",
                    MAX_CHUNKS * CHUNK_CHARS)
    jobs: list[Job] = []
    invented = 0
    failures: list[SourceError] = []
    for chunk in chunks[:MAX_CHUNKS]:
        try:
            found = extract(chunk) or []
        except Exception as exc:  # the extractor is whatever the caller passed
            failures.append(
                exc if isinstance(exc, SourceError)
                else SourceError(f"could not read the page: {_short(exc)}")
            )
            # Once can be a hiccup. Twice, and the rest would likely go the
            # same way, at up to several minutes each.
            if isinstance(exc, StopSource) or len(failures) == 2:
                break
            continue
        for record in found:
            if not isinstance(record, dict):
                continue
            job = _job(record, target)
            if job is None or job.url not in links:
                invented += 1
                continue
            jobs.append(job)
    if invented:
        log.warning("mcp: dropped %d posting(s) whose link is not on the page", invented)
        if not jobs and not failures:
            failures.append(SourceError(
                f"found {invented} posting(s) but none with a link that is on the page"
            ))
    if failures and jobs:
        log.warning("mcp: part of the page could not be read, keeping %d posting(s)", len(jobs))
    return jobs, failures[-1] if failures else None


def _unique(jobs: list[Job]) -> list[Job]:
    # By title too: some boards open every job on the same address.
    return list({(job.url, job.title): job for job in reversed(jobs)}.values())[::-1]


def _read(
    payloads: list, target: str | None, extract: Extractor | None
) -> tuple[list[Job], SourceError | None]:
    """The jobs in a tool's answer, and the problem if only part could be read."""
    target = _base(payloads, target)
    records = _records(payloads)
    if records:
        jobs = [job for job in (_job(record, target) for record in records) if job]
        if len(jobs) < len(records):
            log.warning("mcp: skipped %d record(s) without a usable link",
                        len(records) - len(jobs))
        if not jobs:
            raise SourceError(f"{len(records)} record(s) came back, none with a usable link")
        return jobs, None

    if status := max((_page_status(payload) for payload in payloads), default=0):
        raise SourceError(f"the page answered HTTP {status}")
    if payloads and all(_found_nothing(payload) for payload in payloads):
        return [], None
    page = _page_text(payloads)
    if not page:
        raise SourceError("the tool returned nothing readable")
    if extract is None:
        raise StopSource("the tool returns page text, and no model is set up to read it")
    return _extracted(page, target, extract)


def fetch(
    block: dict,
    extract: Extractor | None = None,
    *,
    errors: list[str] | None = None,
) -> list[Job]:
    """Call the configured tool once per target and return the jobs found.

    `extract(text)` turns page text into records (title, company, url,
    location, description, date). It is called only for a tool that returns
    text, so a tool that returns job records never starts a model.

    One failing target does not lose the others: its message goes to `errors`
    (or the log), and SourceError is raised only when no target worked.
    """
    if not is_enabled(block):
        return []
    server, plan = _server(block), _plan(block)

    jobs: list[Job] = []
    failures: list[str] = []
    for number, target in enumerate(plan.targets, start=1):
        arguments = plan.arguments if target is None else _substitute(plan.arguments, target)
        try:
            payloads = _call_tool(server, plan.tool, arguments)
            if run := _actor_run(payloads):
                payloads = _run_rows(server, run)
            found, problem = _read(payloads, target, extract)
        except SourceError as exc:
            found, problem = [], exc
        except Exception as exc:
            # The answer is a stranger's data in a shape nobody promised. An
            # error it provokes here is this target's and not the whole run's.
            found, problem = [], SourceError(f"unreadable answer ({type(exc).__name__})")
        jobs = _unique(jobs + found)
        if problem:
            label = f"{_short(target, 80)}: " if target else ""
            failures.append(server.redact(f"{label}{problem}"))
            if isinstance(problem, StopSource):
                skipped = len(plan.targets) - number
                if skipped:
                    failures[-1] += f" ({skipped} more target(s) not tried)"
                break
        elif not found:
            log.warning("mcp: no postings found at %s", server.redact(target or plan.tool))

    if failures and len(failures) == number and not jobs:
        raise SourceError("; ".join(failures))
    for failure in failures:
        if errors is None:
            log.warning("mcp: %s", failure)
        else:
            errors.append(failure)
    return jobs
