"""Applying end to end, against small forms served on this machine."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest
from flask import Flask, request

from jobpipe import autoapply, db
from jobpipe.applicant import Applicant
from jobpipe.models import STATUS_APPROVED, Job

SENT: list[dict] = []

PAGE = """<!doctype html><html><body>{body}</body></html>"""


def make_site() -> Flask:
    app = Flask(__name__)

    @app.get("/ad")
    def ad():
        return PAGE.format(body='<h1>AI Engineer</h1><a href="/apply/1">Jetzt bewerben</a>')

    @app.get("/apply/1")
    def first():
        return PAGE.format(body="""
          <form action="/apply/2" method="get">
            <label for="fn">First name</label><input id="fn" name="first_name" required>
            <label for="em">Email</label><input id="em" name="email" type="email" required>
            <button type="submit">Weiter</button>
          </form>""")

    @app.get("/apply/2")
    def second():
        return PAGE.format(body=f"""
          <form action="/done" method="post">
            <input type="hidden" name="first_name" value="{request.args.get('first_name', '')}">
            <label for="why">Why do you want to work with us on this team?</label>
            <textarea id="why" name="why" required></textarea>
            <button type="submit">Bewerbung absenden</button>
          </form>""")

    @app.post("/done")
    def done():
        SENT.append(dict(request.form))
        return PAGE.format(body="<h1>Vielen Dank für Ihre Bewerbung!</h1>")

    @app.get("/captcha-then-form")
    def captcha_then_form():
        # "You" solve it after a moment: the response field gets its token.
        return PAGE.format(body="""
          <form action="/done" method="post">
            <label for="fn">First name</label><input id="fn" name="first_name" required>
            <iframe src="https://www.google.com/recaptcha/api2/anchor" width="300" height="80"></iframe>
            <textarea name="g-recaptcha-response" style="display:none"></textarea>
            <button type="submit">Submit application</button></form>
          <script>setTimeout(() => document.querySelector('[name=g-recaptcha-response]')
            .value = "solved", 1500)</script>""")

    @app.get("/login-then-form")
    def login_then_form():
        # "You" sign in after a moment, and the portal goes on to the form.
        return PAGE.format(body="""<form><label for="u">Email</label><input id="u" name="u">
          <label for="p">Password</label><input id="p" type="password" name="p">
          <button>Sign in</button></form>
          <script>setTimeout(() => location.href = "/apply/1", 1500)</script>""")

    @app.get("/radios")
    def radios():
        return RADIOS.replace("VISA", VISA if request.args.get("visa") else "")

    @app.get("/degree")
    def degree():
        return PAGE.format(body="""
          <form action="/done" method="post">
            <label for="d">Höchster Bildungsabschluss</label>
            <select id="d" name="degree" required><option value="">Bitte wählen</option>
              <option value="b">Bachelor</option><option value="m">Master</option></select>
            <label for="g">Gender</label>
            <select id="g" name="gender"><option value="">-</option>
              <option value="f">Female</option><option value="x">Diverse</option></select>
            <button type="submit">Submit application</button></form>""")

    @app.get("/salary")
    def salary():
        return PAGE.format(body="""
          <form action="/done" method="post">
            <label for="s">Gehaltsvorstellung (brutto pro Jahr)</label><input id="s" name="s" required>
            <button type="submit">Submit application</button></form>""")

    @app.get("/login")
    def login():
        return PAGE.format(body="""<form><label for="u">Email</label><input id="u" name="u">
          <label for="p">Password</label><input id="p" type="password" name="p">
          <button>Sign in</button></form>""")

    @app.get("/captcha")
    def captcha():
        return PAGE.format(body="""<form><label for="n">Name</label><input id="n" name="first_name">
          <iframe src="https://www.google.com/recaptcha/api2/anchor" width="300" height="80"></iframe>
          <button type="submit">Submit</button></form>""")

    return app


@pytest.fixture(scope="module")
def site():
    from werkzeug.serving import make_server

    server = make_server("127.0.0.1", 0, make_site(), threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture
def browser(tmp_path):
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright

    opts = autoapply.Options(show_browser=False, profile_dir=str(tmp_path / "profile"))
    with sync_playwright() as p:
        try:
            context = autoapply.open_browser(p, opts)
        except Exception as exc:  # no usable browser here
            pytest.skip(f"chromium unavailable: {str(exc)[:80]}")
        yield context
        context.close()


ME = Applicant(fields={"first_name": "Ada", "email": "ada@example.com"})


class Writer:
    """A model that answers every question it is asked."""

    def __init__(self):
        self.asked = []

    def complete(self, system, prompt, schema, max_tokens=None):
        questions = [line[2:] for line in prompt.splitlines() if line.startswith("- ")]
        self.asked += questions
        return schema(answers=[{"question": q, "answer": "I build ML systems."} for q in questions])


def job(url, **extra):
    return {"url": url, "output_dir": None, "title": "AI Engineer", "company": "Acme",
            "description": "We build models.", **extra}


def go(browser, url, **kwargs):
    page = browser.new_page()
    try:
        return autoapply.apply_one(page, job(url), ME, kwargs.pop("opts", autoapply.Options()),
                                   **kwargs)
    finally:
        page.close()


def test_from_the_ad_through_two_pages_to_sent(browser, site):
    SENT.clear()
    writer = Writer()
    out = go(browser, f"{site}/ad", backend=writer, send=True,
             opts=autoapply.Options(check_drafts=False))
    assert out.state == autoapply.SENT, out.issues
    assert SENT == [{"first_name": "Ada", "why": "I build ML systems."}]
    assert writer.asked == ["Why do you want to work with us on this team?"]
    assert out.answers["Why do you want to work with us on this team?"]["by"] == "ai"


def test_with_sending_off_it_stops_before_submit(browser, site):
    SENT.clear()
    out = go(browser, f"{site}/apply/1", backend=Writer(), send=False,
             opts=autoapply.Options(check_drafts=False))
    assert out.state == autoapply.READY and SENT == []


def test_drafted_answers_wait_for_you_when_asked_to(browser, site):
    SENT.clear()
    out = go(browser, f"{site}/apply/1", backend=Writer(), send=True)
    assert out.state == autoapply.NEEDS_YOU and SENT == []
    assert out.issues[-1].kind == "answers"
    assert out.issues[-1].questions == ["Why do you want to work with us on this team?"]


def test_your_answer_wins_and_lets_it_through(browser, site):
    SENT.clear()
    question = "Why do you want to work with us on this team?"
    out = go(browser, f"{site}/apply/1", backend=Writer(), send=True,
             given={question: "Your mission."})
    assert out.state == autoapply.SENT, out.issues
    assert SENT[0]["why"] == "Your mission."


def test_a_salary_is_never_guessed(browser, site):
    SENT.clear()
    writer = Writer()
    out = go(browser, f"{site}/salary", backend=writer, send=True)
    assert out.state == autoapply.NEEDS_YOU and SENT == []
    assert out.issues[0].questions == ["Gehaltsvorstellung (brutto pro Jahr)"]
    assert writer.asked == []


def test_a_login_wall_and_a_captcha_stop_the_job(browser, site):
    # Not waiting for you: switched off, or no window for you to do it in.
    login = go(browser, f"{site}/login", send=True,
               opts=autoapply.Options(wait_for_you=False))
    assert (login.state, login.issues[0].kind) == (autoapply.NEEDS_YOU, "login")
    captcha = go(browser, f"{site}/captcha", send=True,
                 opts=autoapply.Options(show_browser=False))
    assert (captcha.state, captcha.issues[0].kind) == (autoapply.NEEDS_YOU, "captcha")


@pytest.mark.parametrize("url", ["https://de.indeed.com/viewjob?jk=1",
                                 "https://www.linkedin.com/jobs/view/1"])
def test_sites_that_forbid_it_are_left_to_you(url):
    out = autoapply.apply_one(None, job(url), ME, autoapply.Options(), send=True)
    assert out.state == autoapply.MANUAL


def test_settings_come_from_the_apply_block():
    config = SimpleNamespace(raw={"apply": {"send": True, "daily_limit": "999", "watch_first": 0}})
    opts = autoapply.options(config)
    assert opts.send and opts.daily_limit == 500 and opts.watch_first == 0
    assert autoapply.options(SimpleNamespace(raw={})) == autoapply.Options()


def test_the_record_of_a_try(tmp_path):
    conn = db.connect(tmp_path / "jobs.db")
    posting = Job(source="m", source_id="1", company="Acme", title="Eng", url="https://x/1")
    fp = posting.fingerprint()
    db.upsert_job(conn, posting)
    db.set_status(conn, fp, STATUS_APPROVED)
    assert [r["fingerprint"] for r in db.apply_queue(conn)] == [fp]
    db.save_apply(conn, fp, "needs_you", "[]", {"Q?": {"answer": "", "by": "you"}})
    assert db.apply_queue(conn) == []                 # stopped: not retried by itself
    assert len(db.apply_queue(conn, [fp])) == 1       # named: tried again
    db.give_answers(conn, fp, {"Q?": "Yes."})
    assert db.apply_answers(db.get(conn, fp)) == {"Q?": "Yes."}
    db.save_apply(conn, fp, "sent", "[]", {})
    row = db.get(conn, fp)
    assert row["status"] == "applied" and db.sent_ever(conn) == 1 and db.sent_today(conn) == 1
    assert json.loads(row["apply_answers"]) == {}


class Picker:
    """A local model that knows the candidate has a master's degree."""

    def __init__(self):
        self.asked = []

    def pick(self, question, options, profile):
        self.asked.append((question, options))
        assert "Ada" in profile
        return "Master" if "Master" in options else None


def test_a_local_model_picks_an_unknown_drop_down(browser, site):
    SENT.clear()
    picker = Picker()
    out = go(browser, f"{site}/degree", picker=picker, send=True,
             opts=autoapply.Options(check_drafts=False))
    assert out.state == autoapply.SENT, out.issues
    assert SENT == [{"degree": "m", "gender": ""}]
    # Never offered the placeholder, never asked about self-identification.
    assert picker.asked == [("Höchster Bildungsabschluss", ["Bachelor", "Master"])]
    assert out.answers["Höchster Bildungsabschluss"] == {"answer": "Master", "by": "ai"}


def test_without_a_local_model_the_drop_down_waits_for_you(browser, site):
    out = go(browser, f"{site}/degree", send=True)
    assert out.state == autoapply.NEEDS_YOU
    assert out.answers["Höchster Bildungsabschluss"] == {"answer": "", "by": "you"}


def test_a_down_local_model_is_no_answer(browser, site):
    from jobpipe.localai import from_settings

    dead = from_settings("qwen2.5:7b", "http://127.0.0.1:9")  # nothing listens there
    out = go(browser, f"{site}/degree", picker=dead, send=True)
    assert out.state == autoapply.NEEDS_YOU


def test_it_waits_while_you_solve_a_captcha_then_carries_on(browser, site, monkeypatch):
    monkeypatch.setattr(autoapply, "notify", lambda *a: None)
    SENT.clear()
    out = go(browser, f"{site}/captcha-then-form", send=True,
             opts=autoapply.Options(check_drafts=False, wait_for_you=True))
    assert out.state == autoapply.SENT, out.issues
    assert SENT[0]["first_name"] == "Ada"


def test_it_waits_while_you_sign_in_then_carries_on(browser, site, monkeypatch):
    monkeypatch.setattr(autoapply, "notify", lambda *a: None)
    SENT.clear()
    out = go(browser, f"{site}/login-then-form", backend=Writer(), send=True,
             opts=autoapply.Options(check_drafts=False, wait_for_you=True))
    assert out.state == autoapply.SENT, out.issues


def test_waiting_gives_up_after_the_time(browser, site, monkeypatch):
    monkeypatch.setattr(autoapply, "notify", lambda *a: None)
    page = browser.new_page()
    try:
        page.goto(f"{site}/captcha")
        started = __import__("time").monotonic()
        assert not autoapply.wait_for_person(page, "captcha", minutes=0.05, poll_ms=200)
        assert __import__("time").monotonic() - started < 10
    finally:
        page.close()


RADIOS = """<!doctype html><html><body>
  <form action="/done" method="post">
    <fieldset><legend>Haben Sie einen Führerschein Klasse B?</legend>
      <label><input type="radio" name="licence" value="ja" required> Ja</label>
      <label><input type="radio" name="licence" value="nein"> Nein</label></fieldset>
    <p>How good is your English?</p>
    <div><label><input type="radio" name="english" value="basic"> Basic</label>
      <label><input type="radio" name="english" value="fluent"> Fluent</label></div>
    VISA
    <button type="submit">Submit application</button></form></body></html>"""
VISA = """<fieldset><legend>Do you need a visa to work here?</legend>
      <label><input type="radio" name="visa" value="y" required> Yes</label>
      <label><input type="radio" name="visa" value="n"> No</label></fieldset>"""


class Knows:
    """A local model that knows the candidate drives and speaks fluent English."""

    def __init__(self):
        self.asked = []

    def pick(self, question, options, profile):
        self.asked.append((question, options))
        return {"Haben Sie einen Führerschein Klasse B?": "Ja",
                "How good is your English?": "Fluent"}.get(question)


def test_a_local_model_answers_radio_buttons(browser, site):
    SENT.clear()
    picker = Knows()
    out = go(browser, f"{site}/radios", picker=picker, send=True,
             opts=autoapply.Options(check_drafts=False))
    assert out.state == autoapply.SENT, out.issues
    assert SENT == [{"licence": "ja", "english": "fluent"}]
    assert picker.asked == [("Haben Sie einen Führerschein Klasse B?", ["Ja", "Nein"]),
                            ("How good is your English?", ["Basic", "Fluent"])]
    assert out.answers["How good is your English?"] == {"answer": "Fluent", "by": "ai"}


def test_radio_questions_only_you_can_answer_wait_for_you(browser, site):
    picker = Knows()
    out = go(browser, f"{site}/radios?visa=1", picker=picker, send=True)
    assert out.state == autoapply.NEEDS_YOU
    assert out.answers["Do you need a visa to work here?"] == {"answer": "", "by": "you"}
    assert all("visa" not in q for q, _ in picker.asked)  # never asked
    # Your answer, given on the dashboard, goes through.
    SENT.clear()
    out = go(browser, f"{site}/radios?visa=1", picker=picker, send=True,
             given={"Do you need a visa to work here?": "No"},
             opts=autoapply.Options(check_drafts=False))
    assert out.state == autoapply.SENT, out.issues
    assert SENT[0]["visa"] == "n"


def test_saved_answers_pick_radio_buttons_without_a_model(browser, site):
    SENT.clear()
    me = Applicant(fields=ME.fields, answers={"Führerschein": "Ja", "your English": "Fluent"})
    page = browser.new_page()
    try:
        out = autoapply.apply_one(page, job(f"{site}/radios"), me, autoapply.Options(), send=True)
    finally:
        page.close()
    assert out.state == autoapply.SENT, out.issues
    assert SENT == [{"licence": "ja", "english": "fluent"}]
