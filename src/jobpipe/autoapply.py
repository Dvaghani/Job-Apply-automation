"""Apply to approved jobs: fill every page of the form, and send it.

`autofill` fills one page and can never press a button. This goes further,
on purpose and only when asked: it clicks through a multi-page form, drafts
answers to open questions with the model, and presses Submit when the
settings say so. What it still never does:

- type a password or create an account (a login wall stops the job);
- solve a CAPTCHA (it stops the job);
- fill a form on a site that forbids automated applying (LinkedIn, Indeed,
  Glassdoor): those are left to you;
- guess what only you know: a required field nothing can answer stops the job.

A stopped job is set aside as "needs you" with the reason, and the next one
starts: nothing waits at an open browser window. Its page screenshots are in
the job folder, under .work/apply/.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from . import folder
from .applicant import Applicant
from .fieldmap import classify, is_credential, is_eeo
from .autofill import (
    FieldPlan, apply_form_url, choose_option, extract_fields, gather_attachments,
    plan_field, resolve_posting, _apply as apply_plan,
)

log = logging.getLogger(__name__)

# -- what a job ends up as --------------------------------------------------

SENT = "sent"            # submitted; the job is marked applied
READY = "ready"          # filled to the last page; sending is switched off
NEEDS_YOU = "needs_you"  # stopped; `issues` says why
MANUAL = "manual"        # a site that forbids automation: apply yourself
STATES = (SENT, READY, NEEDS_YOU, MANUAL)

# A job ad on these sites may not be applied to by a program. Their terms say so.
NO_AUTOMATION = ("linkedin.com", "indeed.", "glassdoor.")
# Boards whose ad links on to the employer's own form. Only that link is
# followed; a form on the board itself is left to you.
FOLLOW_ONLY = ("stepstone.", "xing.com", "monster.", "stellenanzeigen.de", "jobware.de")

MAX_PAGES = 10
SETTLE_MS = 1_500

# Button texts, English and German. Next is tried before submit, because a
# wizard's "Weiter" is often a submit button too.
NEXT = re.compile(
    r"^\s*(next|continue|weiter|fortfahren|nächste[rs]?( schritt)?|save (and|&) continue|"
    r"speichern (und|&) weiter|review|überprüfen)\b", re.I)
SUBMIT = re.compile(
    r"(submit|send application|apply now|absenden|abschicken|bewerbung (ab)?senden|"
    r"jetzt bewerben|bewerben|senden|apply)", re.I)
# On an ad rather than a form: the link that leads to the form.
TO_FORM = re.compile(r"(apply|bewerben|zur bewerbung|zum bewerbungsformular)", re.I)
DONE = re.compile(
    r"(thank you|thanks for (applying|your application)|application (was )?(received|submitted|sent)|"
    r"vielen dank|danke für (ihre|deine) bewerbung|bewerbung (ist )?(eingegangen|erfolgreich|versendet)|"
    r"erfolgreich (übermittelt|versendet|gesendet))", re.I)
CAPTCHA = re.compile(r"(recaptcha|hcaptcha|turnstile|challenges\.cloudflare|captcha)", re.I)

# Fields only you can answer. Never drafted, never guessed.
YOURS = re.compile(
    r"(salary|gehalt|vergütung|einkommen|notice|kündigungsfrist|start date|eintritt|"
    r"verfügbar|available from|starttermin|gender|geschlecht|disab|behinder|ethnic|"
    r"veteran|religion|birth|geburt|nationalit|staatsangeh|visa|permit|aufenthalt|"
    r"criminal|vorstraf|signature|unterschrift|iban|tax|steuer|social security)", re.I)


@dataclass(frozen=True)
class Options:
    """The Applying settings, from config.yaml's `apply:` block."""

    send: bool = False          # press Submit by itself
    check_drafts: bool = True   # AI-written answers wait for you first
    daily_limit: int = 30
    pause_seconds: int = 60
    show_browser: bool = True
    profile_dir: str = "browser-profile"
    # Until this many have been sent, the window is shown and nothing is sent
    # by itself: you watch, check, and press Send.
    watch_first: int = 3
    # Watch every application, not only the first ones.
    watch_always: bool = False
    browser: str = "chromium"
    # At a CAPTCHA or a sign-in, keep the form open (window shown) and wait
    # this long for you to do it, then carry on. 0 = set the job aside.
    wait_for_you: bool = True
    wait_minutes: int = 10


def options(config) -> Options:
    raw = (getattr(config, "raw", None) or {}).get("apply") or {}
    if not isinstance(raw, dict):
        raw = {}
    base = Options()

    def number(key, low, high):
        try:
            return max(low, min(high, int(raw.get(key, getattr(base, key)))))
        except (TypeError, ValueError):
            return getattr(base, key)

    return Options(
        send=bool(raw.get("send", base.send)),
        check_drafts=bool(raw.get("check_drafts", base.check_drafts)),
        daily_limit=number("daily_limit", 1, 500),
        pause_seconds=number("pause_seconds", 0, 3600),
        show_browser=bool(raw.get("show_browser", base.show_browser)),
        profile_dir=str(raw.get("profile_dir") or base.profile_dir),
        watch_first=number("watch_first", 0, 100),
        watch_always=bool(raw.get("watch_always", base.watch_always)),
        browser=str(raw.get("browser") or base.browser).lower()
        if str(raw.get("browser") or base.browser).lower() in BROWSERS else base.browser,
        wait_for_you=bool(raw.get("wait_for_you", base.wait_for_you)),
        wait_minutes=number("wait_minutes", 1, 120),
    )


@dataclass
class Issue:
    kind: str    # "captcha" | "login" | "answers" | "manual" | "stuck" | "error"
    text: str
    questions: list[str] = field(default_factory=list)


@dataclass
class Outcome:
    state: str
    issues: list[Issue] = field(default_factory=list)
    # question -> {"answer": str, "by": "ai" | "you"}: what was typed into open questions.
    answers: dict = field(default_factory=dict)
    url: str = ""

    def note(self) -> str:
        return json.dumps([issue.__dict__ for issue in self.issues], ensure_ascii=False)


# -- the browser ------------------------------------------------------------

# Which browser jobpipe's window is: (engine, channel). Chrome and Edge are
# the ones installed on this computer; the rest are Playwright's own builds.
BROWSERS = {
    "chromium": ("chromium", None),
    "chrome": ("chromium", "chrome"),
    "msedge": ("chromium", "msedge"),
    "firefox": ("firefox", None),
    "webkit": ("webkit", None),
}


class BrowserError(RuntimeError):
    """The chosen browser could not be started, in words fit for the page."""


def open_browser(playwright, opts: Options):
    """jobpipe's own browser, with a profile that stays signed in between runs.

    Each browser keeps its own profile, so switching browser means signing in
    once more. JOBPIPE_CHROMIUM, if set, names the program for the Chromium
    kinds (Brave, Vivaldi and other Chromium browsers work through it).
    """
    import os

    engine, channel = BROWSERS.get(opts.browser, BROWSERS["chromium"])
    profile = Path(opts.profile_dir).expanduser() / opts.browser
    profile.mkdir(parents=True, exist_ok=True)
    try:
        profile.chmod(0o700)  # it holds your sessions
        profile.parent.chmod(0o700)
    except OSError:
        pass
    kwargs = {"headless": not opts.show_browser, "accept_downloads": False}
    launcher = getattr(playwright, engine)
    executable = os.environ.get("JOBPIPE_CHROMIUM") if engine == "chromium" else None
    try:
        if executable:
            return launcher.launch_persistent_context(
                str(profile), executable_path=executable, **kwargs)
        if channel:
            return launcher.launch_persistent_context(str(profile), channel=channel, **kwargs)
        try:
            return launcher.launch_persistent_context(str(profile), **kwargs)
        except Exception as exc:
            # No bundled Chromium: an installed Chrome stands in for it.
            if engine != "chromium" or "Executable doesn't exist" not in str(exc):
                raise
            return launcher.launch_persistent_context(str(profile), channel="chrome", **kwargs)
    except BrowserError:
        raise
    except Exception as exc:
        if "Executable doesn't exist" in str(exc) or "is not found" in str(exc):
            install = channel or engine
            raise BrowserError(
                f"{opts.browser} is not installed for jobpipe. Run: "
                f".venv/bin/python -m playwright install {install}") from None
        raise

# Of those, answers that change from job to job (salary by region, a start
# date that moves): never saved for other forms, typed each time.
EACH_TIME = re.compile(
    r"(salary|gehalt|vergütung|einkommen|start date|starting date|eintritt|verfügbar|"
    r"available from|availability|starttermin|frühest)", re.I)


def site_rule(url: str) -> str:
    """"manual", "follow" or "" (fill it) for the site an address is on."""
    host = (urlsplit(url or "").hostname or "").lower()
    if any(part in host for part in NO_AUTOMATION):
        return "manual"
    if any(part in host for part in FOLLOW_ONLY):
        return "follow"
    return ""


# -- reading the page -------------------------------------------------------

_BUTTONS_JS = """
(() => {
  const out = [];
  let i = 0;
  const seen = (el) => el.offsetParent !== null && !el.disabled;
  document.querySelectorAll(
    'button, input[type=submit], input[type=button], a[role=button], [role=button]'
  ).forEach((el) => {
    if (!seen(el)) return;
    const text = (el.innerText || el.value || el.getAttribute('aria-label') || '').trim();
    if (!text || text.length > 60) return;
    const id = 'jb-' + (i++);
    el.setAttribute('data-jobpipe-button', id);
    out.push({id, text, type: (el.type || '').toLowerCase()});
  });
  return out;
})()
"""

_LINKS_JS = """
(() => Array.from(document.querySelectorAll('a[href]'))
  .filter((a) => a.offsetParent !== null)
  .map((a) => ({text: (a.innerText || a.getAttribute('aria-label') || '').trim().slice(0, 80),
                href: a.href})))()
"""

_CAPTCHA_JS = """
(() => Array.from(document.querySelectorAll('iframe'))
  .filter((f) => { const r = f.getBoundingClientRect(); return r.width > 60 && r.height > 60; })
  .map((f) => f.src || ''))()
"""


def has_captcha(page) -> bool:
    """A CAPTCHA a person still has to solve: a visible challenge frame.

    A solved one leaves its frame on the page, but fills in its response
    field, so a solved CAPTCHA no longer counts.
    """
    try:
        frames = page.evaluate(_CAPTCHA_JS)
        if not any(CAPTCHA.search(src) for src in frames):
            return False
        return not page.evaluate(_SOLVED_JS)
    except Exception:
        return False


# The response fields reCAPTCHA, hCaptcha and Turnstile fill in once solved.
_SOLVED_JS = """() => [...document.querySelectorAll(
  '[name="g-recaptcha-response"],[name="h-captcha-response"],[name="cf-turnstile-response"]'
)].some(e => (e.value || '').trim().length > 0)"""


def has_login(page) -> bool:
    return any(f["type"] == "password" for f in form_frame(page)[1])


def form_frame(page):
    """The frame holding the form, and its fields. Plenty of career sites
    (SAP SuccessFactors, TKMS …) put the form in a frame inside the page."""
    best, fields = page.main_frame, []
    for frame in page.frames:
        try:
            found = extract_fields(frame)
        except Exception:  # a frame mid-navigation, or one we may not read
            continue
        if len(found) > len(fields):
            best, fields = frame, found
    return best, fields


def wait_for_person(page, what: str, minutes: int, title: str = "",
                    poll_ms: int = 2_000) -> bool:
    """Leave the window to you until the CAPTCHA or sign-in is done.

    jobpipe does nothing on the page meanwhile: you solve it, or sign in.
    True once it is gone (or the form was sent); False after `minutes`.
    """
    still = has_captcha if what == "captcha" else has_login
    notify(f"jobpipe needs you: {'a CAPTCHA' if what == 'captcha' else 'a sign-in'}",
           f"{title}: do it in jobpipe's window, and it carries on by itself.")
    try:
        page.bring_to_front()
    except Exception:
        pass
    log.info("waiting up to %d min for you to %s", minutes,
             "solve the CAPTCHA" if what == "captcha" else "sign in")
    deadline = time.monotonic() + minutes * 60
    while time.monotonic() < deadline:
        page.wait_for_timeout(poll_ms)
        try:
            if page.is_closed():
                return False
            page.wait_for_load_state("domcontentloaded", timeout=10_000)
            if not still(page) or DONE.search(page_text(page)):
                return True
        except Exception:
            continue  # mid-navigation: look again
    return False


def notify(title: str, body: str) -> None:
    """A desktop notification, where the desktop has notify-send."""
    tool = shutil.which("notify-send")
    if not tool:
        return
    try:
        subprocess.run([tool, "--app-name=jobpipe", title, body], timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def step_button(page) -> tuple[str, str] | None:
    """("next" | "submit", button id) for the button that ends this page."""
    buttons = page.evaluate(_BUTTONS_JS)
    for wanted, pattern in (("next", NEXT), ("submit", SUBMIT)):
        for button in buttons:
            if pattern.search(button["text"]):
                return wanted, button["id"]
    typed = [b for b in buttons if b["type"] == "submit"]
    if len(typed) == 1:
        return "submit", typed[0]["id"]
    return None


def link_to_form(page, rule: str) -> str | None:
    """On a job ad, where its apply link leads; for a board, only off the board."""
    here = (urlsplit(page.url).hostname or "").lower()
    for link in page.evaluate(_LINKS_JS):
        if not TO_FORM.search(link["text"]) or not link["href"].startswith("http"):
            continue
        there = (urlsplit(link["href"]).hostname or "").lower()
        if rule == "follow" and (there == here or site_rule(link["href"]) == "follow"):
            continue
        return link["href"]
    return None


def screenshot(page, directory: Path | None, n: int) -> None:
    if directory is None:
        return
    target = folder.work_dir(directory) / "apply"
    try:
        target.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(target / f"page-{n}.png"), full_page=True)
    except Exception as exc:  # a screenshot is a record, not a requirement
        log.debug("no screenshot: %s", exc)


# -- answering --------------------------------------------------------------

class DraftAnswer(BaseModel):
    question: str
    answer: str = Field(default="", description="The answer, or empty if only the candidate knows it")


class Drafts(BaseModel):
    answers: list[DraftAnswer]


DRAFT_SYSTEM = """You answer open questions on a job application form for one candidate.

Use only facts from the candidate's resume and the job posting. Never invent \
experience, numbers, dates or qualifications. Answer in the language of the \
question, in the first person, plainly: two to four sentences, at most 600 \
characters, and no dashes. If a question asks for something only the \
candidate can know (salary, notice period, start date, personal or legal \
details, anything not in the resume), leave its answer empty."""


def draft_answers(backend, resume_text: str, row, questions: list[str],
                  strict: bool = False) -> dict[str, str]:
    """The model's answers to open questions, those it could answer.

    `strict` lets a failed model call raise instead of answering nothing.
    """
    if not questions or backend is None:
        return {}
    description = (row["description"] or "")[:4000]
    prompt = (
        f"<resume>\n{resume_text}\n</resume>\n\n<posting>\nCompany: {row['company']}\n"
        f"Title: {row['title']}\n\n{description}\n</posting>\n\nQuestions:\n"
        + "\n".join(f"- {q}" for q in questions)
    )
    try:
        drafts = backend.complete(DRAFT_SYSTEM, prompt, Drafts, max_tokens=2000)
    except Exception as exc:
        if strict:
            raise
        log.warning("no drafted answers: %s", str(exc)[:120])
        return {}
    asked = {q.casefold(): q for q in questions}
    out = {}
    for item in drafts.answers:
        question = asked.get(item.question.strip().casefold())
        if question and item.answer.strip() and not YOURS.search(question):
            out[question] = item.answer.strip()[:1500]
    return out


def is_open_question(f: dict) -> bool:
    """A free-text field asking something the profile does not hold."""
    return f["tag"] == "textarea" or (
        f["type"] in ("", "text") and len(f.get("label") or "") > 25)


# -- one job ----------------------------------------------------------------

def apply_one(page, row, applicant: Applicant, opts: Options, *, backend=None,
              resume_text: str = "", given: dict | None = None,
              send: bool | None = None, language: str = "en") -> Outcome:
    """Fill a job's form page by page; send it if `send` (default: settings).

    `given` holds answers you typed for this job, question -> text. They win
    over everything else, and with them a job that stopped can go through.
    """
    given = dict(given or {})
    send = opts.send if send is None else send
    output_dir = Path(row["output_dir"]) if row["output_dir"] else None
    attachments = applicant.with_documents(
        gather_attachments(output_dir, language) if output_dir else {})
    outcome = Outcome(state=NEEDS_YOU)

    url = apply_form_url(row["url"])
    rule = site_rule(url)
    if rule == "manual":
        outcome.state = MANUAL
        outcome.issues.append(Issue("manual", f"{urlsplit(url).hostname} does not allow "
                                    "applying by a program. Apply there yourself."))
        return outcome

    landed, note = resolve_posting(page, url)
    page.wait_for_timeout(SETTLE_MS)
    if note:
        log.info("%s", note)

    followed = 0
    for n in range(1, MAX_PAGES + 1):
        outcome.url = page.url
        screenshot(page, output_dir, n)
        try:
            if n > 1 and DONE.search(page_text(page)):
                outcome.state = SENT  # you sent it yourself while jobpipe waited
                return outcome
        except Exception:
            pass
        waiting = opts.wait_for_you and opts.show_browser
        if has_captcha(page):
            if waiting and wait_for_person(page, "captcha", opts.wait_minutes,
                                           row["title"] or ""):
                page.wait_for_timeout(SETTLE_MS)
                continue
            outcome.issues.append(Issue("captcha", "The form shows a CAPTCHA. Open it in "
                                        "jobpipe's browser and finish it yourself."))
            return outcome

        form, fields = form_frame(page)
        if any(f["type"] == "password" for f in fields):
            if waiting and wait_for_person(page, "login", opts.wait_minutes,
                                           row["title"] or ""):
                page.wait_for_timeout(SETTLE_MS)
                continue
            outcome.issues.append(Issue("login", f"{urlsplit(page.url).hostname} wants you "
                                        "signed in. Sign in once in jobpipe's browser, then retry."))
            return outcome

        if not fields:
            # Still on the ad: follow its apply link, if there is one to follow.
            target = link_to_form(page, rule) if followed < 2 else None
            if target is None and rule == "follow":
                outcome.state = MANUAL
                outcome.issues.append(Issue("manual", "This ad's application stays on the "
                                            "job board. Apply there yourself."))
                return outcome
            if target is None:
                outcome.issues.append(Issue("stuck", "No application form found on "
                                            f"{urlsplit(page.url).hostname}."))
                return outcome
            followed += 1
            page.goto(target, wait_until="domcontentloaded")
            page.wait_for_timeout(SETTLE_MS)
            rule = site_rule(page.url)
            if rule == "manual":
                outcome.state = MANUAL
                outcome.issues.append(Issue("manual", f"{urlsplit(page.url).hostname} does not "
                                            "allow applying by a program. Apply there yourself."))
                return outcome
            continue

        open_left = _fill(form, fields, applicant, attachments, given, outcome,
                          backend, resume_text, row, opts)
        if open_left:
            outcome.issues.append(Issue(
                "answers", "Questions only you can answer.", open_left))
        drafts = [q for q, a in outcome.answers.items() if a["by"] == "ai"]

        step = step_button(form)
        if step is None:
            outcome.issues.append(Issue("stuck", "No Next or Submit button found on this page."))
            return outcome
        kind, button = step
        if open_left:
            return outcome
        if kind == "next":
            form.locator(f'[data-jobpipe-button="{button}"]').click()
            page.wait_for_load_state("domcontentloaded")
            page.wait_for_timeout(SETTLE_MS)
            continue

        if drafts and opts.check_drafts:
            outcome.issues.append(Issue("answers", "Check the answers the AI wrote.", drafts))
            return outcome
        if not send:
            outcome.state = READY
            return outcome
        before = form.url
        form.locator(f'[data-jobpipe-button="{button}"]').click()
        try:
            page.wait_for_load_state("domcontentloaded", timeout=20_000)
        except Exception:
            pass
        page.wait_for_timeout(3 * SETTLE_MS)
        screenshot(page, output_dir, n + 1)
        if _sent(page, before, form):
            outcome.state = SENT
            outcome.url = page.url
            return outcome
        outcome.issues.append(Issue("stuck", "Submit was pressed, but no confirmation "
                                    "appeared. Check the form in jobpipe's browser."))
        return outcome

    outcome.issues.append(Issue("stuck", f"More than {MAX_PAGES} pages; stopped."))
    return outcome


def page_text(page) -> str:
    """The visible text of the page and its frames."""
    parts = []
    for frame in page.frames:
        try:
            parts.append(frame.inner_text("body")[:20_000])
        except Exception:
            continue
    return "\n".join(parts)


def _sent(page, before: str, form=None) -> bool:
    if DONE.search(page_text(page)):
        return True
    # Left the form, and the form is gone: most portals land on a thank-you page.
    where = form if form is not None else page
    try:
        moved = where.url != before
    except Exception:
        moved = True
    return moved and not form_frame(page)[1]


@dataclass
class Choice:
    """What one field gets, and who decided: "you", "ai", or "" (your details)."""

    plan: FieldPlan
    question: str = ""
    answer: str = ""
    by: str = ""


def decide(fields, applicant, attachments, given=None, *, backend=None,
           resume_text: str = "", row=None) -> tuple[list[Choice], list[str]]:
    """What to put in every field of one page. No browser, so the extension
    and Apply share it. Returns the choices, and the required questions
    nothing could answer.

    The order, per field: your answer for this job, your details and saved
    answers, then the model for open questions. What only you know is never
    given to the model; a drop-down or radio button nothing knows is yours.
    """
    given = dict(given or {})
    choices: list[Choice] = []
    unanswered: list[str] = []
    spread_documents(fields, attachments)
    def need(question: str) -> None:
        if question and question not in unanswered:
            unanswered.append(question)

    groups = radio_groups(fields)
    for question, buttons in groups.items():
        choice = _radio_choice(question, buttons, applicant, given)
        if choice is not None:
            choices.append(choice)
        elif any(b.get("required") for b in buttons) and not any(b.get("checked") for b in buttons):
            need(question)
    grouped = {id(f) for buttons in groups.values() for f in buttons}

    pending: list[dict] = []
    for f in fields:
        if id(f) in grouped:
            continue
        question = f.get("label") or f.get("ariaLabel") or f.get("placeholder") or ""
        if question in given:
            plan = plan_field(f, Applicant(fields={}, answers={question: given[question]}),
                              attachments)
            if plan.action == "filled":
                choices.append(Choice(plan, question, given[question], "you"))
                continue
        plan = plan_field(f, applicant, attachments)
        if plan.action == "filled":
            choices.append(Choice(plan))
            continue
        if plan.action == "unmatched" and is_open_question(f) and not YOURS.search(question):
            pending.append(f)
        elif f.get("required") and plan.key != "password" and not (f.get("value") or "").strip():
            if f["type"] not in ("checkbox", "radio") or f.get("tag") == "select":
                need(question or f.get("name") or "(unlabelled field)")

    if pending:
        questions = [f.get("label") or f.get("ariaLabel") for f in pending]
        drafted = (draft_answers(backend, resume_text, row, questions)
                   if backend is not None and row is not None else {})
        for f, question in zip(pending, questions):
            answer = drafted.get(question)
            plan = (plan_field(f, Applicant(fields={}, answers={question: answer}), attachments)
                    if answer else None)
            if plan is not None and plan.action == "filled":
                choices.append(Choice(plan, question, answer, "ai"))
            elif f.get("required"):
                need(question)
    return choices, unanswered


def spread_documents(fields, attachments: dict) -> None:
    """Several single-file "Weitere Anhänge" fields: one of your documents
    each, in order, instead of the first one in all of them. Each such field
    gets its own key in `attachments` ("other_documents:2" …)."""
    docs = attachments.get("other_documents")
    if not isinstance(docs, list) or len(docs) < 2:
        return
    singles = [f for f in fields if f.get("type") == "file" and not f.get("multiple")
               and classify(label=f.get("label", ""), name=f.get("name", ""),
                            aria_label=f.get("ariaLabel", ""),
                            field_type="file") == "other_documents"]
    for n, f in enumerate(singles[1:], start=2):
        if n > len(docs):
            break
        attachments[f"other_documents:{n}"] = [docs[n - 1]]
        f["jobpipe_kind"] = f"other_documents:{n}"


def _fill(page, fields, applicant, attachments, given, outcome, backend,
          resume_text, row, opts) -> list[str]:
    """Fill one page. Returns the required questions still unanswered."""
    choices, unanswered = decide(fields, applicant, attachments, given,
                                 backend=backend, resume_text=resume_text, row=row)
    for choice in choices:
        done = _try(page, choice.plan, attachments)
        if choice.by and done:
            outcome.answers[choice.question] = {"answer": choice.answer, "by": choice.by}
        elif choice.by and choice.question:
            unanswered.append(choice.question)
    for question in unanswered:
        outcome.answers.setdefault(question, {"answer": "", "by": "you"})
    return [q for q, a in outcome.answers.items() if not a["answer"]]


def radio_groups(fields) -> dict[str, list[dict]]:
    """Radio buttons by the question their group asks, for groups with a question."""
    by_name: dict[str, list[dict]] = {}
    for f in fields:
        if f.get("type") == "radio" and f.get("name") and f.get("group"):
            by_name.setdefault(f["name"], []).append(f)
    return {buttons[0]["group"]: buttons for buttons in by_name.values() if len(buttons) > 1}


def _radio_choice(question, buttons, applicant, given):
    """One button of a group: your answer for this job, then your saved answers."""
    if any(b.get("checked") for b in buttons):
        return None  # already answered, by you or the portal
    choices = [{"text": b.get("label") or "", "value": b["id"]} for b in buttons
               if (b.get("label") or "").strip()]
    key = classify(label=question, name=buttons[0].get("name", ""), placeholder="",
                   aria_label="", field_type="radio")
    if question in given:
        found = _button(choices, given[question], question, "you")
        if found is not None:
            return found
    if YOURS.search(question) or is_eeo(key) or is_credential(key, "radio"):
        return None
    known = applicant.answer_for(question)
    found = _button(choices, known, question, "") if known else None
    if found is not None:
        return found
    return None


def _button(choices, answer, question, by) -> Choice | None:
    """The radio button whose label matches `answer`."""
    button = choose_option(choices, answer)
    if button is None:
        return None
    label = next(c["text"] for c in choices if c["value"] == button)
    return Choice(FieldPlan(button, label, None, "filled", "radio", "true", label),
                  question, label, by)


def _try(page, plan, attachments) -> bool:
    try:
        apply_plan(page.locator(f'[data-jobpipe-id="{plan.id}"]'), plan, attachments)
        return True
    except Exception as exc:
        log.info("could not fill %s: %s", plan.label[:40], str(exc)[:80])
        return False


# -- many jobs --------------------------------------------------------------

def run(config, conn, fingerprints: list[str] | None = None, *, send: bool | None = None,
        limit: int | None = None) -> dict:
    """Apply to approved jobs one by one. Returns counts per state."""
    from playwright.sync_api import sync_playwright

    from . import applicant as applicant_mod
    from . import db, language as language_mod, llm
    from .resume import load as load_resume

    opts = options(config)
    if opts.watch_always or db.sent_ever(conn) < opts.watch_first:
        # Still being watched: in plain sight, and you press Send.
        opts = Options(**{**opts.__dict__, "show_browser": True, "send": False})
        send = False if send is None else send
        log.info("watching: %d of the first %d applications sent so far",
                 db.sent_ever(conn), opts.watch_first)
    applicant = applicant_mod.load(config.applicant_path)
    queue = db.apply_queue(conn, fingerprints)
    # Tailoring is yours (with Add skills and your edits): Apply only sends
    # what you have prepared, and never writes a resume or letter itself.
    for r in queue:
        if not r["tailored_at"]:
            log.info("%s @ %s: not tailored yet, skipped: tailor it first",
                     r["title"], r["company"])
    rows = [r for r in queue if r["tailored_at"]]
    room = max(0, opts.daily_limit - db.sent_today(conn))
    if limit is not None:
        room = min(room, limit)
    rows = rows[:room]
    counts = {state: 0 for state in STATES}
    if not rows:
        log.info("nothing to apply to: no tailored approved jobs (daily limit %d)",
                 opts.daily_limit)
        return counts
    try:
        backend = llm.build(config)
    except Exception as exc:
        log.warning("no model for open questions: %s", exc)
        backend = None

    with sync_playwright() as p:
        context = open_browser(p, opts)
        try:
            for i, row in enumerate(rows):
                row = db.get(conn, row["fingerprint"])
                if not row["tailored_at"]:
                    log.warning("%s @ %s: not tailored, skipped", row["title"], row["company"])
                    continue
                language = (folder.shown_language(row["output_dir"])
                            or language_mod.of_posting(row))
                resume_text = load_resume(config.resume_for(language)).full_text()[:6000] \
                    if backend else ""
                page = context.new_page()
                try:
                    outcome = apply_one(page, row, applicant, opts, backend=backend,
                                        resume_text=resume_text,
                                        given=db.apply_answers(row), send=send,
                                        language=language)
                except Exception as exc:  # one broken form must not stop the rest
                    outcome = Outcome(NEEDS_YOU, [Issue("error", str(exc)[:200])])
                finally:
                    page.close()
                db.save_apply(conn, row["fingerprint"], outcome.state, outcome.note(),
                              outcome.answers)
                conn.commit()
                counts[outcome.state] += 1
                log.info("%s @ %s: %s%s", row["title"], row["company"], outcome.state,
                         "".join(f" ({i.text})" for i in outcome.issues[:1]))
                if i + 1 < len(rows) and opts.pause_seconds:
                    time.sleep(opts.pause_seconds)
        finally:
            context.close()
    return counts


def open_for_you(config, url: str = "") -> None:
    """Open jobpipe's browser for you to sign in, until you close it."""
    from playwright.sync_api import sync_playwright

    opts = options(config)
    with sync_playwright() as p:
        context = open_browser(p, Options(**{**opts.__dict__, "show_browser": True}))
        page = context.pages[0] if context.pages else context.new_page()
        if url:
            page.goto(url, wait_until="domcontentloaded")
        print("jobpipe's browser is open. Sign in where you need to; close it when done.")
        try:
            context.wait_for_event("close", timeout=0)
        except Exception:
            pass
