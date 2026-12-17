"""The endpoints the Chrome extension talks to.

The extension exists because Playwright always launches a throwaway profile:
it can never have the passwords, cookies and SSO sessions of the browser you
actually use, and most employer portals want you signed in. Running in your
own Chrome solves that — at the cost of no longer being a browser this
program controls.

So the split is: the extension reads the page and writes to it, and this
module decides what should go where. All the policy — which field is which,
what counts as a credential, what is yours to answer — stays in Python, in
the same `plan_field` that `jobpipe apply` uses. A JavaScript reimplementation
of that would agree with this one right up until somebody edited one of them.

Kept apart from `web.py` because the trust model is different. The dashboard
is same-origin and its own pages call it; an extension has no stable origin,
so these routes authenticate with a bearer token instead.
"""

from __future__ import annotations

import json
import logging
import secrets
from pathlib import Path
from urllib.parse import quote

from flask import jsonify, request, send_file

from . import applicant as applicant_mod
from . import autofill, db
from . import folder as folder_mod
from .config import Config
from .models import STATUS_APPROVED, found_on

log = logging.getLogger(__name__)

TOKEN_FILE = ".jobpipe-token"

# The only filenames ever served out of an application folder. An allowlist
# rather than sanitising whatever arrived: the request picks from this, it
# does not describe a path.
# The only names a request can ask for. Markdown is served as plain text on
# purpose: browsers download text/markdown instead of showing it, and the
# point of these links is to read the thing without leaving the page.
SERVABLE = {
    folder_mod.RESUME_PDF: "application/pdf",
    folder_mod.COVER_PDF: "application/pdf",
    folder_mod.NOTES: "text/plain; charset=utf-8",
}


def load_or_create_token(path: str | Path = TOKEN_FILE) -> str:
    """The shared secret between this server and the extension.

    Persisted so it survives a restart — a token that changed every time
    would mean re-pasting it into the extension every morning.
    """
    file = Path(path)
    if file.exists():
        token = file.read_text(encoding="utf-8").strip()
        if token:
            return token
    token = secrets.token_urlsafe(24)
    file.write_text(token + "\n", encoding="utf-8")
    log.info("wrote a new extension token to %s", file)
    return token


def job_folder(row) -> Path | None:
    """Where a job's tailored documents live, if it has been tailored.

    Accepts either separator. Rows written on Windows hold backslashes, and
    those are not path separators on Linux — without this, moving the
    database to another machine makes every tailored job look untailored.
    """
    if not row or not row["output_dir"]:
        return None
    folder = Path(str(row["output_dir"]).replace("\\", "/"))
    if not folder.is_dir():
        return None
    folder_mod.work_dir(folder)  # sorts out one made before `.work` existed
    return folder


def servable_path(row, name: str) -> Path | None:
    """Resolve one allowlisted filename inside a job's folder, or None.

    The folder comes from the database and the name from a fixed set, so
    there is nothing here for a traversal to work on — the containment check
    is belt and braces.
    """
    if name not in SERVABLE:
        return None
    folder = job_folder(row)
    if folder is None:
        return None
    path = (folder / name).resolve()
    if not path.is_file() or folder.resolve() not in path.parents:
        return None
    return path


def documents_for(row) -> list[dict]:
    """Which of a job's tailored documents actually exist."""
    folder = job_folder(row)
    if folder is None:
        return []
    return [
        {"name": name, "size": (folder / name).stat().st_size}
        for name in SERVABLE
        if (folder / name).is_file()
    ]


def job_summary(row) -> dict:
    return {
        "fingerprint": row["fingerprint"],
        "title": row["title"],
        "company": row["company"],
        "location": row["location"],
        "url": row["url"],
        "found_on": found_on(row),
        "apply": apply_summary(row),
        "score": row["score"],
        "reason": row["score_reason"],
        "tailored": bool(row["tailored_at"]),
        "output_dir": row["output_dir"],
        # Absolute, because the point of showing it is pasting it into a
        # file-upload dialog when the autofill misses.
        "folder": str(job_folder(row).resolve()) if job_folder(row) else None,
        "documents": [d["name"] for d in documents_for(row)],
    }


def apply_summary(row) -> dict:
    """How applying to a job went: its state, what stopped it, its answers."""
    keys = row.keys()

    def loaded(name, empty):
        try:
            return json.loads(row[name]) if name in keys and row[name] else empty
        except ValueError:
            return empty

    return {
        "state": row["apply_state"] if "apply_state" in keys else None,
        "issues": loaded("apply_note", []),
        "answers": loaded("apply_answers", {}),
    }


def attachments_for(row, language: str = "en") -> tuple[dict, str | None]:
    """The files to attach for a job, rendering the PDF if it isn't there yet.

    Returns the mapping and a note when something could not be prepared —
    a missing resume is worth saying out loud rather than silently filling
    every field except the one that matters.
    """
    folder = job_folder(row)
    if folder is None:
        return {}, "this job has not been tailored yet — no resume to attach"
    try:
        return autofill.gather_attachments(folder, language), None
    except Exception as exc:  # rendering the PDF needs a browser
        log.warning("could not prepare attachments: %s", exc)
        return {}, f"could not prepare the resume: {str(exc)[:80]}"


def register(app, config: Config, token: str, conn_factory) -> None:
    """Add the /ext routes to an existing app."""

    def authorized() -> bool:
        header = request.headers.get("Authorization", "")
        presented = header[7:].strip() if header.startswith("Bearer ") else ""
        # Constant-time: this is a secret, compare it like one.
        return bool(presented) and secrets.compare_digest(presented, token)

    def extension_origin() -> str:
        origin = request.headers.get("Origin", "")
        if origin.startswith(("chrome-extension://", "moz-extension://", "safari-web-extension://")):
            return origin
        return ""

    @app.before_request
    def _require_token():
        if not request.path.startswith("/ext/"):
            return None
        if request.method == "OPTIONS" and extension_origin():
            return "", 204
        if not authorized():
            return jsonify(error="bad or missing extension token"), 401
        return None

    @app.after_request
    def _ext_cors(response):
        if request.path.startswith("/ext/"):
            origin = extension_origin()
            if origin:
                response.headers["Access-Control-Allow-Origin"] = origin
                response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
                response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
                response.headers["Access-Control-Allow-Private-Network"] = "true"
                response.headers.add("Vary", "Origin")
        return response

    @app.get("/ext/ping")
    def ext_ping():
        rows = db.by_status(conn_factory(), STATUS_APPROVED)
        return jsonify(ok=True, approved=len(rows))

    @app.get("/ext/jobs")
    def ext_jobs():
        rows = db.by_status(conn_factory(), STATUS_APPROVED)
        return jsonify(jobs=[job_summary(r) for r in rows])

    @app.post("/ext/plan")
    def ext_plan():
        body = request.get_json(silent=True) or {}
        fields = body.get("fields")
        if not isinstance(fields, list):
            return jsonify(error="expected a list of fields"), 400

        language = str(body.get("language") or config.language or "en").lower()
        row = db.get(conn_factory(), body["job"]) if body.get("job") else None
        attachments, note = attachments_for(row, language) if row else ({}, None)

        try:
            me = applicant_mod.load(config.applicant_path)
        except applicant_mod.ApplicantError as exc:
            return jsonify(error=str(exc)), 400
        attachments = me.with_documents(attachments)

        choices, unanswered = decide_for(row, fields, me, attachments, language)
        chosen = {c.plan.id for c in choices}
        actions = []
        for choice in choices:
            actions.append(action_for(choice.plan, row, attachments,
                                      by=choice.by, question=choice.question))
        for f in fields:  # the rest, so the panel can say why
            if f.get("id") not in chosen and f.get("type") != "radio":
                actions.append(action_for(autofill.plan_field(f, me, attachments), row,
                                          attachments))

        return jsonify(
            actions=actions,
            filled=sum(1 for a in actions if a["action"] == "filled"),
            drafted=sum(1 for a in actions if a.get("by") == "ai"),
            needs=unanswered,
            note=note,
        )

    def decide_for(row, fields, me, attachments, language):
        """Apply's answer logic: your details, saved answers, and (with a job
        picked) the model for open questions."""
        from . import autoapply, onboarding
        from .resume import load as load_resume

        backend, resume_text, given = None, "", {}
        if row is not None:
            given = db.apply_answers(row)
            try:
                resume_text = load_resume(config.resume_for(language)).full_text()[:6000]
                backend, _ = onboarding.backend_for(config, None)
            except Exception as exc:  # fill what needs no model
                log.warning("no model for open questions: %s", str(exc)[:160])
        return autoapply.decide(fields, me, attachments, given, backend=backend, resume_text=resume_text, row=row)

    def action_for(plan, row, attachments, by="", question=""):
        action = {
            "id": plan.id, "label": plan.label, "key": plan.key,
            "action": plan.action, "how": plan.how, "value": plan.value,
            "detail": plan.detail, "by": by, "question": question,
        }
        if plan.how == "file" and plan.action == "filled":
            # The bytes come from these URLs, never inline.
            if plan.value.startswith("other_documents"):
                action["files"] = [{"filename": p.name, "url": f"/ext/doc/{quote(p.name)}"}
                                   for p in attachments[plan.value]]
            elif row is not None:
                name = Path(str(attachments[plan.value])).name
                action["files"] = [{"filename": name,
                                    "url": f"/ext/file/{row['fingerprint']}/{name}"}]
            if action.get("files"):
                action["filename"], action["url"] = (action["files"][0]["filename"],
                                                     action["files"][0]["url"])
            action["value"] = ""
        return action

    @app.get("/ext/doc/<name>")
    def ext_doc(name):
        from . import documents

        path = documents.find(config.applicant_path, name)
        if path is None:
            return jsonify(error="no such document"), 404
        return send_file(path, mimetype=documents.TYPES.get(path.suffix.lower(),
                                                            "application/octet-stream"))

    @app.get("/ext/file/<fingerprint>/<name>")
    def ext_file(fingerprint, name):
        row = db.get(conn_factory(), fingerprint)
        path = servable_path(row, name)
        if path is None:
            return jsonify(error="no such document"), 404
        return send_file(path, mimetype=SERVABLE[name].split(";")[0])
