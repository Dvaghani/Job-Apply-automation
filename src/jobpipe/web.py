"""Local dashboard: run the pipeline, and make the call on every job.

Two pages, one server. `/` runs commands and shows what came back; `/review`
is the queue where you approve or reject. Both bind to localhost only — this
lists everything you are applying to, and it is not something to put on a
network.

The dashboard starts commands but never decides anything. Approving a job is
still a click you make, and `apply` still hands you the browser without
touching Submit. Automating the running was always the point; automating the
judgement was never it.
"""

from __future__ import annotations

import logging
import functools
import ipaddress
import json
import os
import subprocess
import sys
import threading
from dataclasses import asdict
from pathlib import Path

from flask import (
    Flask, g, jsonify, redirect, render_template, request, send_file, url_for
)

from . import language as language_mod
from . import documents as documents_mod
from . import db, edit, extapi, onboarding, settings as settings_mod, skills, tailor, tasks
from . import folder as folder_mod
from . import translate
from . import writing as writing_mod
from .config import AUTO, BACKEND_ALIASES, Config, ConfigError, load_config
from .models import (
    found_on,
    STATUS_APPLIED,
    STATUS_APPROVED,
    STATUS_NEW,
    STATUS_REJECTED,
    STATUS_SCORED,
    manual_job,
    unsolicited_job,
)
from .resume import STYLES, ResumeError

# Generous for any real posting; a limit so a stray paste of a whole web
# page (or something worse) doesn't land in the database and the prompt.
MAX_PASTED_DESCRIPTION = 60_000
MAX_PASTED_FIELD = 300


def open_folder(folder) -> None:
    """Show a folder in the desktop's file manager."""
    path = str(folder)
    if sys.platform == "win32":
        os.startfile(path)  # noqa: S606 - a directory, not a command
    elif sys.platform == "darwin":
        subprocess.run(["open", path], check=True)
    else:
        subprocess.run(["xdg-open", path], check=True)


# A view, not a status: "scored, but under the threshold". These jobs still
# have status `scored` in the database — nothing has been decided about them.
BELOW = "below"


def _job_json(row) -> dict:
    """One job as the dashboard sees it — the same shape the extension gets."""
    return extapi.job_summary(row)


def _config_summary(config: Config) -> dict:
    sources = config.sources or {}
    named = {
        "greenhouse": config.greenhouse_boards,
        "lever": config.lever_sites,
        "ashby": config.ashby_orgs,
        "smartrecruiters": config.smartrecruiters_companies,
    }
    active = [f"{name} ({len(v)})" for name, v in named.items() if v]
    adzuna = config.adzuna
    if adzuna.get("app_id"):
        queries = adzuna.get("queries") or []
        active.append(f"adzuna ({len(queries)} queries, {adzuna.get('country', '?')})")
    for key, block in config.mcp_blocks:
        if settings_mod.mcp_enabled(block):
            targets = block.get("targets") or []
            provider = settings_mod.mcp_provider(block)
            name = str(block.get("name") or "").strip() or key
            active.append(f"{name} ({len(targets)} targets, {provider})")
    return {
        "path": config.path,
        "backend": config.backend,
        "model": (
            "automatic model" if config.active_model == AUTO else config.active_model
        ),
        "min_score": config.min_score,
        "sources": active or ["none configured"],
    }


# A tool list is written by whoever runs the MCP server. Enough to choose a
# tool by; not enough to fill the page.
MAX_MCP_TOOLS = 200
MAX_TOOL_TEXT = 400

MCP_MISSING = (
    "MCP support is not installed. Run `pip install -e .` in the project "
    "folder, then restart the dashboard."
)


def _tool_json(tool: dict) -> dict:
    required = tool.get("required")
    return {
        "name": str(tool.get("name") or "")[:200],
        "description": str(tool.get("description") or "").strip()[:MAX_TOOL_TEXT],
        "required": [str(r)[:100] for r in required[:20]]
        if isinstance(required, list) else [],
    }


def _provider_defaults() -> dict:
    """What choosing an MCP provider fills in. Empty if MCP support is not
    installed: the rest of the settings page has to work without it."""
    try:
        providers = settings_mod.mcp_providers()
    except ImportError:
        return {}
    out = {}
    for name, info in providers.items():
        arguments = info.get("arguments") or ""
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments, ensure_ascii=False)
        out[name] = {
            "label": info.get("label") or name,
            "url": info.get("url") or "", "env": info.get("env") or "",
            "tool": info.get("tool") or "", "arguments": arguments,
            "docs": info.get("docs") or "",
        }
    return out


def _is_local_host(header: str, given: str = "") -> bool:
    """Whether a Host header names this dashboard.

    DNS rebinding: a site points its own name at 127.0.0.1, and the browser
    then treats the dashboard as that site's own server. Origin and Host
    agree, so comparing the two proves nothing. The name itself does. An
    address is always fine, because rebinding only works through a name.
    """
    host = header.strip().lower()
    if host.startswith("["):
        host = host[1:].partition("]")[0]
    else:
        host = host.partition(":")[0]
    if host == "localhost" or host.endswith(".localhost"):
        return True
    if given and host == given.strip().lower():
        return True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _one_at_a_time(lock):
    """Keep requests that write the same files from running into each other."""
    def wrap(view):
        @functools.wraps(view)
        def locked(*args, **kwargs):
            with lock:
                return view(*args, **kwargs)
        return locked
    return wrap


# Where files live stays as the dashboard started with it: the open database
# and the documents it serves. Models, backend, filters … are read again.
_KEPT_ON_RELOAD = frozenset({"path", "output_dir", "resume_paths", "first_run"})


def _mtime(path) -> float:
    try:
        return Path(path).stat().st_mtime
    except (OSError, TypeError):
        return 0.0


def create_app(
    config: Config, runner: tasks.Runner | None = None, token: str | None = None,
    host: str = "",
) -> Flask:
    """`host` is the name the dashboard was told to listen on, if any."""
    app = Flask(__name__)
    app.runner = runner or tasks.Runner(config_path=config.path)
    app.ext_token = token or extapi.load_or_create_token()
    # Requests run in parallel (see serve). These two guard what is shared:
    # the files of one's profile, and the documents rendered for a job.
    profile_files = threading.Lock()
    documents = threading.Lock()

    # config.yaml is read again whenever it changes (from Settings or by
    # hand), so a new model or backend applies without restarting. The same
    # Config object is updated in place: everything here holds on to it.
    seen = {"mtime": _mtime(config.path)}
    reloading = threading.Lock()

    def reload_config(force: bool = False) -> None:
        if not getattr(config, "path", ""):
            return
        mtime = _mtime(config.path)
        if not force and mtime == seen["mtime"]:
            return
        with reloading:
            try:
                fresh = load_config(config.path)
            except (ConfigError, OSError, ValueError) as exc:
                logging.getLogger(__name__).warning("config.yaml not reloaded: %s", exc)
                return
            for key, value in vars(fresh).items():
                if key not in _KEPT_ON_RELOAD and not key.endswith("_path"):
                    setattr(config, key, value)
            seen["mtime"] = mtime

    @app.before_request
    def _fresh_config():
        reload_config()

    # Run schema setup and migration once at startup rather than per request:
    # each request opens its own connection for thread safety, and running
    # DDL on every request would take a write lock even on read-only pages.
    if str(config.db_path) != ":memory:":
        db.connect(config.db_path).close()

    def conn():
        # One per request, which runs in one thread: SQLite connections cannot
        # be shared between threads. Commands run in their own processes and
        # open their own, so a long ingest never blocks this — WAL lets them
        # overlap.
        if "conn" not in g:
            g.conn = db.connect(config.db_path, init=str(config.db_path) == ":memory:")
        return g.conn

    @app.teardown_appcontext
    def _close_conn(_exc):
        held = g.pop("conn", None)
        if held is not None:
            held.close()

    def rows(status: str):
        if status == STATUS_SCORED:
            return db.review_queue(conn(), min_score=config.min_score)
        if status == BELOW:
            return db.below_threshold(conn(), min_score=config.min_score)
        return db.by_status(conn(), status)

    def counts() -> dict:
        """Status counts, plus what the review queue will actually show.

        `stats["scored"]` counts every scored job; the queue only shows those
        at or above `min_score`. Reporting the first as "to review" is how the
        dashboard ends up promising 240 and the page delivering none.
        """
        stats = db.stats(conn())
        ready = len(db.review_queue(conn(), min_score=config.min_score))
        stats["to_review"] = ready
        stats["below"] = stats["scored"] - ready
        return stats

    def state_payload() -> dict:
        current = app.runner.current()
        return {
            "stats": counts(),
            "min_score": config.min_score,
            "approved": [_job_json(r) for r in db.by_status(conn(), STATUS_APPROVED)],
            "current": current.state() if current else None,
            # Every running command, without its output: which lanes are busy.
            "running": [{"id": t.id, "command": t.command, "label": t.label,
                         "lane": t.lane, "elapsed": round(t.elapsed)}
                        for t in app.runner.running_tasks()],
        }

    app.add_template_filter(found_on, "found_on")

    @app.template_filter("flags")
    def _flags(value):
        if not value:
            return []
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return []

    # -- guard -----------------------------------------------------------

    @app.before_request
    def _known_host_only():
        """On every route, reads included: a rebound page can read answers."""
        if _is_local_host(request.host, host):
            return None
        return jsonify(
            error="This dashboard does not answer to that name. Open it by "
            "its address, or start it with --host and the name you want to use."
        ), 403

    @app.before_request
    def _same_origin_only():
        """Keep other pages in the browser from driving this one.

        The JSON endpoints start processes. A page on any other site can POST
        to localhost without reading the response, so requiring a JSON body
        (which forces a CORS preflight a plain form cannot send) and matching
        Origin is what stops a stray tab from running your pipeline.
        """
        if request.method == "GET" or not request.path.startswith("/api/"):
            return None
        origin = request.headers.get("Origin")
        if origin and origin not in (
            f"http://{request.host}", f"https://{request.host}"
        ):
            return jsonify(error="cross-origin request refused"), 403
        if request.path == "/api/onboarding/parse" and request.files:
            return None  # multipart resume upload; origin already checked
        if not request.is_json:
            return jsonify(error="expected a JSON body"), 415
        return None

    @app.errorhandler(settings_mod.SettingsError)
    def _unreadable_config(exc):
        if request.path.startswith("/api/"):
            return jsonify(error=str(exc)), 500
        return f"{exc}. Fix it in an editor, then reload this page.", 500, {
            "Content-Type": "text/plain; charset=utf-8"}

    # -- pages -----------------------------------------------------------

    @app.route("/")
    def dashboard():
        if getattr(config, "first_run", False) and not onboarding.is_onboarded(config):
            return redirect(url_for("onboarding_page"))
        return render_template(
            "dashboard.html",
            page="dashboard",
            commands=tasks.COMMANDS,
            lanes={name: spec.lane for name, spec in tasks.COMMANDS.items()},
            config=_config_summary(config),
            ext_token=app.ext_token,
            extension_dir=str(extapi.Path(__file__).parent / "extension"),
            stats=counts(),
            approved=[_job_json(r) for r in db.by_status(conn(), STATUS_APPROVED)],
            onboarded=onboarding.is_onboarded(config),
        )

    @app.route("/onboarding")
    def onboarding_page():
        return render_template(
            "onboarding.html", page="onboarding",
            backends=onboarding.detect_backends(config),
            onboarded=onboarding.is_onboarded(config),
        )

    @app.route("/profile")
    def profile_page():
        resume = {}
        path = extapi.Path(config.resume_path)
        if path.exists():
            try:
                resume = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                resume = {}
        return render_template(
            "profile.html", page="profile", resume=resume,
            onboarded=bool(resume),
            backends=onboarding.detect_backends(config),
            german=translate.status(config, "de"),
        )

    @app.route("/cover/<fingerprint>")
    def cover_editor(fingerprint):
        row = db.get(conn(), fingerprint)
        if row is None:
            return "no such job", 404
        # The same folder Save writes to, so what opens is what gets saved.
        folder = _cover_folder(row)
        if not folder.is_dir():
            folder = None
        letters = {}
        if folder:
            work = folder_mod.work_dir(folder)
            for lang in ("en", "de"):
                path = work / f"cover-letter{folder_mod.suffix_for(lang)}.md"
                if path.is_file():
                    letters[lang] = (path.stat().st_mtime,
                                     path.read_text(encoding="utf-8").strip())
        letters = {lang: v for lang, v in letters.items() if v[1]}
        # Opens on the letter that was made for this job: the one on top in
        # the folder, else the newest. An empty page here reads as "your
        # letter is gone", or as a new letter instead of the tailored one.
        shown = folder_mod.shown_language(folder) if folder else ""
        language = request.args.get("language")
        if language not in ("en", "de"):
            if shown in letters:
                language = shown
            elif letters:
                language = max(letters, key=lambda lang: letters[lang][0])
            else:
                language = config.language if config.language in ("en", "de") else "en"
        text = letters.get(language, (0, ""))[1]
        return render_template(
            "cover.html", page="dashboard", job=_job_json(row),
            cover_text=text, language=language, made=sorted(letters),
            has_pdf=bool(folder) and language == shown
            and (folder / folder_mod.COVER_PDF).exists(),
            writing=writing_mod.load(getattr(config, "writing_path", "writing.json")),
        )

    @app.route("/settings")
    def settings():
        writing = writing_mod.load(getattr(config, "writing_path", "writing.json"))
        # Which scraper setup the MCP card shows: a saved one, or a new one.
        setups = settings_mod.mcp_setups(config.path)
        slot = request.args.get("mcp") or "mcp"
        if slot == "new":
            # Under the address it will be saved at, so a reload stays on it.
            return redirect(url_for(
                "settings", mcp=settings_mod.next_slot(config.path) or "mcp",
                _anchor="source-mcp"))
        try:
            slot = settings_mod.check_slot(slot)
        except settings_mod.SettingsError:
            slot = "mcp"
        return render_template(
            "settings.html",
            page="settings",
            groups=dict(settings_mod.grouped()),
            values=settings_mod.read(config.path, slot),
            mcp_slot=slot,
            mcp_setups=setups,
            mcp_next=settings_mod.next_slot(config.path),
            sources=settings_mod.SOURCES,
            status=settings_mod.source_status(config.path),
            backend_aliases=BACKEND_ALIASES,
            mcp_providers=_provider_defaults(),
            config_path=str(extapi.Path(config.path).resolve()),
            writing=writing,
            writing_values=asdict(writing),
            tones=writing_mod.TONES,
            backends=onboarding.detect_backends(config),
            detail_fields=applicant_details(),
            details=applicant_values(),
            documents=[p.name for p in documents_mod.listed(config.applicant_path)],
        )

    def applicant_details():
        from .applicant import DETAILS
        return DETAILS

    def applicant_values():
        from .applicant import details
        return details(config.applicant_path)

    @app.post("/api/documents")
    def api_documents_add():
        upload = request.files.get("file")
        if upload is None or not upload.filename:
            return jsonify(error="pick a file"), 400
        try:
            documents_mod.save(config.applicant_path, upload.filename,
                               upload.read(documents_mod.MAX_BYTES + 1))
        except documents_mod.DocumentError as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(documents=[p.name for p in documents_mod.listed(config.applicant_path)])

    @app.post("/api/documents/remove")
    def api_documents_remove():
        name = str((request.get_json(silent=True) or {}).get("name") or "")
        if not documents_mod.remove(config.applicant_path, name):
            return jsonify(error="no such document"), 404
        return jsonify(documents=[p.name for p in documents_mod.listed(config.applicant_path)])

    @app.post("/api/applicant/details")
    def api_applicant_details():
        from . import applicant as applicant_mod

        body = request.get_json(silent=True) or {}
        values = body.get("details")
        if not isinstance(values, dict) or not all(isinstance(v, str) for v in values.values()):
            return jsonify(error="details must map fields to text"), 400
        try:
            applicant_mod.save_details(config.applicant_path, values)
        except (OSError, applicant_mod.ApplicantError) as exc:
            return jsonify(error=str(exc)), 500
        return jsonify(details=applicant_mod.details(config.applicant_path))

    @app.route("/review")
    def review():
        status = request.args.get("status", STATUS_SCORED)
        if status not in (
            STATUS_NEW, STATUS_SCORED, STATUS_APPROVED, STATUS_APPLIED,
            STATUS_REJECTED, BELOW,
        ):
            status = STATUS_SCORED
        return render_template(
            "review.html",
            page="review",
            jobs=rows(status),
            status=status,
            stats=counts(),
            min_score=config.min_score,
        )

    DECISIONS = {
        "approve": STATUS_APPROVED,
        "reject": STATUS_REJECTED,
        "applied": STATUS_APPLIED,
    }

    @app.post("/decide/<fingerprint>")
    def decide(fingerprint):
        action = request.form.get("action")
        mapping = DECISIONS
        if action not in mapping:
            return "unknown action", 400
        db.set_status(conn(), fingerprint, mapping[action])
        conn().commit()
        target = request.form.get("from", STATUS_SCORED)
        if target == "dashboard":
            return redirect(url_for("dashboard"))
        following = request.form.get("next")
        return redirect(url_for(
            "review", status=target, _anchor=f"job-{following}" if following else None))

    # -- api -------------------------------------------------------------

    @app.get("/doc/<fingerprint>/<name>")
    def document(fingerprint, name):
        """Serve a tailored document to the dashboard itself.

        No token, unlike the extension's copy of this: it is same-origin, and
        a page on another site can issue the request but cannot read the
        response without CORS headers, which are not sent.
        """
        path = extapi.servable_path(db.get(conn(), fingerprint), name)
        if path is None:
            return "no such document", 404
        return send_file(path, mimetype=extapi.SERVABLE[name].split(";")[0])

    @app.post("/api/reveal/<fingerprint>")
    def reveal(fingerprint):
        """Open a job's folder in the system file manager.

        The dashboard runs on the machine you are sitting at, so this is the
        shortest path from "the autofill missed the upload" to "here are the
        files". It opens a folder and nothing else — the path comes from the
        database, never from the request.
        """
        folder = extapi.job_folder(db.get(conn(), fingerprint))
        if folder is None:
            return jsonify(error="nothing tailored for this job yet"), 404
        try:
            open_folder(folder)
        except OSError as exc:
            return jsonify(error=f"could not open the folder: {exc}"), 500
        return jsonify(ok=True, folder=str(folder.resolve()))

    @app.post("/api/decide/<fingerprint>")
    def api_decide(fingerprint):
        """Record a decision without navigating away.

        The review page can afford a form post and a redirect. The dashboard
        cannot: reloading it throws away whatever was set up in the command
        panel, so marking a job applied would quietly reset the tailoring
        language back to English.
        """
        body = request.get_json(silent=True) or {}
        status = DECISIONS.get(body.get("action"))
        if status is None:
            return jsonify(error="unknown action"), 400
        db.set_status(conn(), fingerprint, status)
        conn().commit()
        return jsonify(ok=True, **state_payload())

    @app.get("/api/answer/jobs")
    def api_answer_jobs():
        """Tailored jobs, newest first: the ones a form question is likely for."""
        found = conn().execute(
            "SELECT fingerprint, title, company FROM jobs WHERE tailored_at IS NOT NULL"
            " ORDER BY tailored_at DESC LIMIT 60").fetchall()
        return jsonify(jobs=[dict(r) for r in found])

    @app.post("/api/answer")
    def api_answer():
        """An answer to one question copied from any application form."""
        from . import applicant as applicant_mod
        from . import autoapply
        from .resume import load as load_resume

        body = request.get_json(silent=True) or {}
        question = " ".join(str(body.get("question") or "").split())[:500]
        row = db.get(conn(), str(body.get("fingerprint") or ""))
        if not question:
            return jsonify(error="paste a question first"), 400
        if row is None:
            return jsonify(error="pick a job"), 400
        try:
            known = applicant_mod.load(config.applicant_path).answer_for(question)
        except applicant_mod.ApplicantError:
            known = None
        if known:
            return jsonify(answer=known, note="From your saved answers.")
        if autoapply.YOURS.search(question):
            return jsonify(answer="", note="Only you can answer this one "
                           "(salary, dates, personal or legal details)."), 200
        language = (folder_mod.shown_language(Path(row["output_dir"]))
                    if row["output_dir"] else "") or language_mod.of_posting(row)
        try:
            backend, _ = onboarding.backend_for(config, None)
            resume_text = load_resume(config.resume_for(language)).full_text()[:6000]
            found = autoapply.draft_answers(backend, resume_text, row, [question], strict=True)
        except Exception as exc:
            return jsonify(error=str(exc)[:300]), 502
        answer = found.get(question, "")
        return jsonify(answer=answer, note="" if answer else
                       "Your resume does not say enough to answer this; answer it yourself.")

    @app.post("/api/answer/remember")
    def api_answer_remember():
        from . import applicant as applicant_mod

        body = request.get_json(silent=True) or {}
        question, answer = str(body.get("question") or ""), str(body.get("answer") or "")
        if not question.strip() or not answer.strip():
            return jsonify(error="nothing to save"), 400
        from .autoapply import EACH_TIME
        if EACH_TIME.search(question):
            return jsonify(error="Salary and start date change from job to job, "
                           "so they aren't saved: type them on each form."), 400
        try:
            applicant_mod.remember(config.applicant_path, {question: answer})
        except (OSError, applicant_mod.ApplicantError) as exc:
            return jsonify(error=str(exc)), 500
        return jsonify(ok=True)

    @app.post("/api/apply/<fingerprint>/answers")
    def api_apply_answers(fingerprint):
        """Your answers to a job's form questions; optionally kept for every form."""
        from . import applicant as applicant_mod

        body = request.get_json(silent=True) or {}
        given = body.get("answers")
        if not isinstance(given, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in given.items()):
            return jsonify(error="answers must map questions to text"), 400
        given = {k[:300]: v.strip()[:3000] for k, v in given.items() if v.strip()}
        if db.get(conn(), fingerprint) is None:
            return jsonify(error="no such job"), 404
        db.give_answers(conn(), fingerprint, given)
        conn().commit()
        from .autoapply import EACH_TIME
        reusable = {q: a for q, a in given.items() if not EACH_TIME.search(q)}
        if body.get("remember") and reusable:
            try:
                applicant_mod.remember(config.applicant_path, reusable)
            except (OSError, applicant_mod.ApplicantError) as exc:
                return jsonify(error=f"saved for this job, not in applicant.yaml: {exc}"), 500
        return jsonify(ok=True, **state_payload())

    @app.post("/api/add")
    def api_add():
        """Add a job from a pasted title and description, approved.

        With `kind: "unsolicited"` it is a role nobody advertised: the
        company profile and the role you aim for stand in for the posting.

        For the posting no source found — a company site, a referral, a
        LinkedIn listing — and for replacing a cut-off description: the
        same title and company as a fetched job updates that job instead.
        """
        body = request.get_json(silent=True) or {}
        unsolicited = body.get("kind") == "unsolicited"
        fields = {
            key: str(body.get(key) or "").strip()
            for key in ("title", "company", "url", "location", "description")
        }
        extra = {
            key: str(body.get(key) or "").strip()
            for key in ("company_info", "contact")
        }
        if unsolicited:
            # No posting to paste: the role you aim for, the company you
            # write to, and something about either to tailor from.
            if not fields["title"] or not fields["company"]:
                return jsonify(
                    error="an unsolicited application needs the role you are "
                          "aiming for and the company"
                ), 400
            if not fields["description"] and not extra["company_info"]:
                return jsonify(
                    error="add the company profile or a description of the role "
                          "— the tailoring is built from them"
                ), 400
        elif not fields["title"] or not fields["description"]:
            return jsonify(error="a job needs both a title and a description"), 400
        if len(fields["description"]) + len(extra["company_info"]) > MAX_PASTED_DESCRIPTION:
            return jsonify(error="that description is too long to be one posting"), 400
        for key in ("title", "company", "location"):
            if len(fields[key]) > MAX_PASTED_FIELD:
                return jsonify(error=f"the {key} is too long"), 400
        if len(extra["contact"]) > MAX_PASTED_FIELD:
            return jsonify(error="the contact person is too long"), 400
        if fields["url"] and not fields["url"].lower().startswith(("http://", "https://")):
            return jsonify(error="the link must start with http:// or https://"), 400

        job = unsolicited_job(**fields, **extra) if unsolicited else manual_job(**fields)
        outcome = db.add_manual(conn(), job)
        conn().commit()
        return jsonify(
            ok=True, fingerprint=job.fingerprint(), outcome=outcome, **state_payload()
        )

    @app.post("/api/settings")
    def api_settings():
        """Apply an edit to config.yaml.

        The commands run in processes of their own and read the file again,
        and this server reloads it here, so nothing needs a restart.
        """
        body = request.get_json(silent=True) or {}
        with settings_mod._saving:
            try:
                slot = settings_mod.check_slot(body.get("mcp_slot"))
                changed = settings_mod.write(config.path, body.get("values") or {}, slot)
            except settings_mod.SettingsError as exc:
                return jsonify(error=str(exc), field=exc.key), 400
            values = settings_mod.read(config.path, slot)
            status = settings_mod.source_status(config.path)
        reload_config(force=True)
        return jsonify(
            ok=True,
            changed=changed,
            restart_required=False,
            values=values,
            status=status,
            mcp_setups=settings_mod.mcp_setups(config.path),
        )

    @app.post("/api/settings/mcp/remove")
    def api_mcp_remove():
        """Delete one scraper setup, its token with it."""
        body = request.get_json(silent=True) or {}
        try:
            settings_mod.remove_mcp(config.path, body.get("slot"))
        except settings_mod.SettingsError as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(ok=True, mcp_setups=settings_mod.mcp_setups(config.path))

    @app.get("/api/models")
    def api_models():
        """What the provider offers right now, for one backend.

        Asked for by the page after it has rendered: a slow CLI or an
        unreachable API must delay one dropdown, not the whole page.
        """
        # A GET, so the JSON-body guard does not cover it, and it can start
        # a CLI. Another site could not read the answer but could keep
        # asking; browsers label such a request, so refuse it by the label.
        if request.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
            return jsonify(error="cross-origin request refused"), 403
        backend = request.args.get("backend", "")
        if backend not in {s.backend for s in settings_mod.SETTINGS if s.backend}:
            return jsonify(error="no such backend"), 400
        from . import model_catalog

        return jsonify(model_catalog.list_models(
            backend, refresh=request.args.get("refresh") == "1"))

    @app.post("/api/mcp/test")
    def api_mcp_test():
        """Connect to the MCP server as filled in, and list its tools.

        Works on unsaved values, so a setup can be checked before it is
        saved. Nothing is called: a call costs credits.
        """
        body = request.get_json(silent=True) or {}
        try:
            block, note = settings_mod.mcp_test_block(
                config.path, body, settings_mod.check_slot(body.get("slot")))
        except ImportError:
            return jsonify(error=MCP_MISSING), 501
        except settings_mod.SettingsError as exc:
            return jsonify(error=str(exc)), 400

        from .sources.base import SourceError

        def safe(text: str) -> str:
            # The adapter already keeps the token out of its messages. A
            # server can echo it back in an error, and this is the last stop
            # before the browser.
            return settings_mod.without_secrets(text, block)[:500]

        try:
            from .sources import mcp

            tools = mcp.test_connection(block)["tools"]
        except SourceError as exc:
            return jsonify(error=safe(settings_mod.plain(exc)), note=note), 502
        except ImportError:
            return jsonify(error=MCP_MISSING), 501
        tools = [_tool_json(t) for t in tools[:MAX_MCP_TOOLS]]
        for tool in tools:
            tool["name"] = safe(tool["name"])
            tool["description"] = safe(tool["description"])
            tool["required"] = [safe(r) for r in tool["required"]]
        return jsonify(ok=True, tools=tools, note=note)

    @app.post("/api/probe")
    def api_probe():
        """Live count for one search term, so it can be judged before use.

        Bundesagentur only: it is free and unmetered. Adzuna costs quota
        from a small monthly allowance, which is not something a page should
        spend on every keystroke.
        """
        from .sources import arbeitsagentur
        from .sources.base import SourceError

        body = request.get_json(silent=True) or {}
        query = str(body.get("query") or "").strip()
        if not query:
            return jsonify(error="no search term"), 400

        try:
            _, found = arbeitsagentur.search(
                query,
                where=str(body.get("where") or ""),
                radius_km=body.get("umkreis"),
                max_days_old=body.get("max_days_old"),
                exclude_staffing=bool(body.get("exclude_staffing", True)),
                size=1,
            )
        except SourceError as exc:
            return jsonify(error=str(exc)[:140]), 502
        return jsonify(query=query, count=found)

    @app.get("/api/state")
    def api_state():
        return jsonify(state_payload())

    @app.post("/api/run")
    def api_run():
        body = request.get_json(silent=True) or {}
        try:
            task = app.runner.start(body.get("command"), body.get("options"))
        except tasks.TaskError as exc:
            return jsonify(error=str(exc)), 409
        return jsonify(task=task.state())

    @app.get("/api/task/<task_id>")
    def api_task(task_id):
        task = app.runner.get(task_id)
        if task is None:
            return jsonify(error="no such task"), 404
        return jsonify(task=task.state(cursor=request.args.get("cursor", 0, type=int)))

    # What the page may say to a waiting command — an allowlist, like the
    # commands themselves. Arbitrary text from a request never reaches a
    # process's stdin.
    INSTRUCTIONS = {"": "\n", "fill": "fill\n"}

    @app.post("/api/task/<task_id>/send")
    def api_send(task_id):
        body = request.get_json(silent=True) or {}
        instruction = str(body.get("text", "")).strip().lower()
        if instruction not in INSTRUCTIONS:
            return jsonify(error="not an instruction this page can send"), 400
        try:
            app.runner.send(task_id, INSTRUCTIONS[instruction])
        except tasks.TaskError as exc:
            return jsonify(error=str(exc)), 409
        return jsonify(ok=True)

    @app.post("/api/task/<task_id>/stop")
    def api_stop(task_id):
        try:
            app.runner.stop(task_id)
        except tasks.TaskError as exc:
            return jsonify(error=str(exc)), 404
        return jsonify(ok=True)


    # -- onboarding / profile / writing / cover letter --------------------

    @app.get("/api/backends")
    def api_backends():
        return jsonify(backends=onboarding.detect_backends(config),
                       onboarded=onboarding.is_onboarded(config))

    @app.post("/api/onboarding/parse")
    def api_onboarding_parse():
        backend_id = None
        text = ""
        if request.files and "resume" in request.files:
            upload = request.files["resume"]
            backend_id = request.form.get("backend")
            try:
                text = onboarding.extract_text(upload.filename or "", upload.read())
            except onboarding.OnboardingError as exc:
                return jsonify(error=str(exc)), 400
        else:
            body = request.get_json(silent=True) or {}
            text = str(body.get("text") or "")
            backend_id = body.get("backend")
        if not text.strip():
            return jsonify(error="upload a resume file or paste its text"), 400
        try:
            backend, chosen = onboarding.backend_for(config, backend_id)
            resume = onboarding.keep_interests(
                config, onboarding.parse_resume_text(backend, text))
        except Exception as exc:  # backend missing, signed out, bad reply
            return jsonify(error=str(exc)), 502
        return jsonify(ok=True, backend=chosen, resume=resume)

    @app.post("/api/onboarding/save")
    @_one_at_a_time(profile_files)
    def api_onboarding_save():
        body = request.get_json(silent=True) or {}
        try:
            result = onboarding.save_resume(config, body.get("resume") or {})
        except Exception as exc:
            return jsonify(error=str(exc)), 400
        config.first_run = False
        result["german"] = translate.status(config, "de")
        return jsonify(**result)

    @app.post("/api/profile/translate")
    @_one_at_a_time(profile_files)
    def api_profile_translate():
        """Make the German master from the English one.

        `only_if_needed` is what the page sends by itself after a save: it
        makes one when there is none or the made one is out of date, and
        never replaces one written by hand.
        """
        body = request.get_json(silent=True) or {}
        language = body.get("language") or "de"
        if language not in translate.LANGUAGES:
            return jsonify(error=f"no {language} resume can be made"), 400
        info = translate.status(config, language)
        if body.get("only_if_needed") and info["exists"] and (
                not info["translated"] or not info["stale"]):
            return jsonify(ok=True, made=False, german=info)
        try:
            backend, chosen = onboarding.backend_for(config, body.get("backend"))
            result = translate.create_master(config, backend, language)
        except translate.TranslateError as exc:
            return jsonify(error=str(exc)), 400
        except Exception as exc:  # backend missing, signed out, bad reply
            return jsonify(error=str(exc)), 502
        return jsonify(ok=True, made=True, backend=chosen,
                       german=translate.status(config, language), **result)

    @app.post("/api/profile/website")
    @_one_at_a_time(profile_files)
    def api_profile_website():
        body = request.get_json(silent=True) or {}
        try:
            return jsonify(**onboarding.save_website(config, body.get("website")))
        except onboarding.OnboardingError as exc:
            return jsonify(error=str(exc)), 400

    @app.get("/api/writing")
    def api_writing_get():
        return jsonify(writing=asdict(writing_mod.load(
            getattr(config, "writing_path", "writing.json"))),
            tones=writing_mod.TONES)

    @app.post("/api/writing")
    @_one_at_a_time(profile_files)
    def api_writing_save():
        body = request.get_json(silent=True) or {}
        settings = writing_mod.WritingSettings(
            tone=str(body.get("tone") or "natural"),
            custom_tone=str(body.get("custom_tone") or ""),
            system_prompt=str(body.get("system_prompt") or ""),
            system_prompt_scope=str(body.get("system_prompt_scope") or "both"),
            stories=str(body.get("stories") or ""),
            stories_scope=str(body.get("stories_scope") or "cover"),
        )
        saved = writing_mod.save(
            getattr(config, "writing_path", "writing.json"), settings)
        return jsonify(ok=True, writing=asdict(saved))

    def _cover_folder(row):
        folder = extapi.job_folder(row)
        if folder is None:
            # Tailoring has not run; the editor still needs somewhere to
            # save, using the same folder tailoring would choose.
            from .tailor import output_dir
            folder = output_dir(config.output_dir, row)
        return folder

    @app.post("/api/cover/<fingerprint>/save")
    @_one_at_a_time(documents)
    def api_cover_save(fingerprint):
        from .resume import load as load_resume
        from .tailor import write_cover_letter
        row = db.get(conn(), fingerprint)
        if row is None:
            return jsonify(error="no such job"), 404
        body = request.get_json(silent=True) or {}
        text = str(body.get("text") or "").strip()
        language = body.get("language") if body.get("language") in ("en", "de") else "en"
        if not text:
            return jsonify(error="the cover letter is empty"), 400
        try:
            # Only the letterhead comes from it, so no German master is no
            # reason to refuse saving a German letter.
            resume = load_resume(translate.master_or_english(config, language))
        except Exception as exc:
            return jsonify(error=str(exc)), 400
        folder = _cover_folder(row)
        written = write_cover_letter(folder, resume, text, row, language)
        if not row["output_dir"]:
            db.mark_tailored(conn(), fingerprint, str(folder))
            conn().commit()
        return jsonify(ok=True, written=[p.name for p in written if p.parent == folder],
                       folder=str(folder.resolve()))

    @app.post("/api/cover/<fingerprint>/regenerate")
    def api_cover_regenerate(fingerprint):
        from .resume import load as load_resume
        from .tailor import regenerate_cover_letter
        row = db.get(conn(), fingerprint)
        if row is None:
            return jsonify(error="no such job"), 404
        body = request.get_json(silent=True) or {}
        language = body.get("language") if body.get("language") in ("en", "de") else "en"
        try:
            backend, chosen = onboarding.backend_for(config, body.get("backend"))
            resume = load_resume(translate.ensure_master(config, language, backend))
            extra = skills.not_listed(resume, skills.chosen(row))
            resume = skills.with_skills(resume, extra, language)
            text = regenerate_cover_letter(
                backend, resume, row, language,
                brief=config.load_cover_brief(language),
                writing=writing_mod.load(
                    getattr(config, "writing_path", "writing.json")),
                instruction=str(body.get("instruction") or ""),
                current=str(body.get("current") or ""),
                extra_skills=extra,
            )
        except Exception as exc:
            return jsonify(error=str(exc)), 502
        return jsonify(ok=True, backend=chosen, text=text)

    # -- skills to add to a tailored resume -----------------------------------

    def _skills_job(fingerprint, language):
        """The job and the resume it would be tailored from, or an error reply."""
        from .resume import load as load_resume

        row = db.get(conn(), fingerprint)
        if row is None:
            return None, None, (jsonify(error="no such job"), 404)
        try:
            # Skills are tool names, the same in both languages: a missing
            # German master is no reason to refuse.
            return row, load_resume(translate.master_or_english(config, language)), None
        except (ResumeError, ConfigError) as exc:
            return None, None, (jsonify(error=str(exc)), 400)

    def _language(value):
        return value if value in ("en", "de") else "en"

    @app.get("/api/skills/<fingerprint>")
    def api_skills(fingerprint):
        """What was added before, and what the posting names and the resume lacks."""
        row, resume, problem = _skills_job(
            fingerprint, _language(request.args.get("language")))
        if problem:
            return problem
        language = request.args.get("language")
        if language not in ("en", "de"):
            # Automatic: the language this job's resume was made in.
            language = (folder_mod.shown_language(Path(row["output_dir"]))
                        if row["output_dir"] else None) or language_mod.of_posting(row)
        # The model's, from tailoring, first: it reads the whole posting, not
        # only words on a list. Then the list's, where it found more.
        found = []
        if row["output_dir"]:
            found = [dict(s.model_dump(), source="ai") for s in
                     tailor.saved_suggestions(Path(row["output_dir"]), language)]
        try:
            local = skills.suggest_local(resume, row)
        except skills.SkillsError:
            local = []
        for s in local:
            if not any(skills.same(s.name, f["name"]) for f in found):
                found.append(dict(s.model_dump(), source="list"))
        return jsonify(chosen=skills.chosen(row), suggestions=found)

    @app.post("/api/skills/<fingerprint>")
    @_one_at_a_time(documents)
    def api_skills_save(fingerprint):
        """Remember the skills, and put them in the resume if there is one."""
        body = request.get_json(silent=True) or {}
        row = db.get(conn(), fingerprint)
        if row is None:
            return jsonify(error="no such job"), 404
        try:
            names = skills.clean(body.get("skills"))
            made = _has_resume(row)
            if made:
                _not_while_tailoring()
                tailor.change_skills(config, row, names)
        except (ValueError, ConfigError, ResumeError) as exc:
            return jsonify(error=str(exc)), 400
        db.save_extra_skills(conn(), fingerprint, names)
        conn().commit()
        return jsonify(ok=True, chosen=names, rebuilt=made, pdf=_has_pdf(row))

    # -- editing the tailored resume -----------------------------------------

    def _has_resume(row) -> bool:
        return bool(row["output_dir"]) and bool(tailor.load_states(Path(row["output_dir"])))

    def _has_pdf(row) -> bool:
        return bool(row["output_dir"]) and (
            Path(row["output_dir"]) / folder_mod.RESUME_PDF).is_file()

    def _not_while_tailoring() -> None:
        task = app.runner.current("pipeline")
        if task is not None and task.command in ("tailor", "run", "rerender"):
            raise ValueError("a resume is being tailored right now. Save again when it is done.")

    @app.route("/resume/<fingerprint>")
    def resume_editor(fingerprint):
        row = db.get(conn(), fingerprint)
        if row is None:
            return "no such job", 404
        directory = Path(row["output_dir"]) if row["output_dir"] else None
        made = {lang: t for t, lang in tailor.load_states(directory)} if directory else {}
        shown = folder_mod.shown_language(directory) if directory else ""
        language = request.args.get("language")
        if language not in made:
            language = shown if shown in made else next(iter(made), "en")
        sheet, problem = None, ""
        if made:
            try:
                sheet = edit.to_form(config, row, made[language], language)
            except (ValueError, ConfigError, ResumeError) as exc:
                problem = str(exc)
        return render_template(
            "resume.html", page="dashboard", job=_job_json(row), sheet=sheet,
            problem=problem, language=language, made=sorted(made),
            has_pdf=language == shown and _has_pdf(row),
            styles=STYLES, style=tailor.saved_style(
                directory, language, tailor.default_style(config)) if made else "",
        )

    @app.post("/api/resume/<fingerprint>/style")
    @_one_at_a_time(documents)
    def api_resume_style(fingerprint):
        """Lay a tailored resume out in another style. No model is asked."""
        row = db.get(conn(), fingerprint)
        if row is None or not row["output_dir"]:
            return jsonify(error="this job has no tailored resume yet"), 404
        body = request.get_json(silent=True) or {}
        try:
            _not_while_tailoring()
            tailor.change_style(config, row, str(body.get("style") or ""))
        except (ValueError, ConfigError, ResumeError) as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(ok=True, pdf=_has_pdf(row))

    @app.post("/api/resume/<fingerprint>/save")
    @_one_at_a_time(documents)
    def api_resume_save(fingerprint):
        row = db.get(conn(), fingerprint)
        if row is None:
            return jsonify(error="no such job"), 404
        body = request.get_json(silent=True) or {}
        try:
            _not_while_tailoring()
            added, findings = edit.save(config, row, body)
        except (ValueError, ConfigError, ResumeError) as exc:
            return jsonify(error=str(exc)), 400
        db.save_extra_skills(conn(), fingerprint, added)
        conn().commit()
        return jsonify(ok=True, pdf=_has_pdf(row), check=[str(f) for f in findings])

    extapi.register(app, config, app.ext_token, conn)
    # Planning a form renders the resume's PDF if there is none yet.
    app.view_functions["ext_plan"] = _one_at_a_time(documents)(
        app.view_functions["ext_plan"])
    return app


def serve(config: Config, host: str = "127.0.0.1", port: int = 5000) -> None:
    # Bind to localhost only. See the module docstring.
    # Threaded, because some requests wait on something slow (a provider's model
    # list, an MCP server) and the rest of the page must not wait with them.
    create_app(config, host=host).run(host=host, port=port, threaded=True)
