"""Telling a German posting from an English one."""

from __future__ import annotations

from jobpipe import language

GERMAN = """Wir suchen dich als Software Engineer (m/w/d). Deine Aufgaben: Du entwickelst
mit uns Lösungen für unsere Kunden und bist Teil eines Teams, das auf Qualität setzt.
Dein Profil: Erfahrung mit Python und Kenntnisse in Docker sind ein Plus."""

ENGLISH = """We are looking for a Software Engineer (m/w/d) to join our team in Berlin.
You will build services with Python and Docker, and work with our customers.
Your experience with cloud platforms is a plus."""


def test_a_german_posting_is_german():
    assert language.detect(GERMAN) == "de"


def test_an_english_posting_from_germany_is_english():
    assert language.detect(ENGLISH) == "en"


def test_too_little_text_keeps_the_default():
    assert language.detect("Python Docker", default="de") == "de"
    assert language.detect("", default="en") == "en"


def test_the_title_counts_too():
    row = {"title": "Entwickler (m/w/d)", "description": GERMAN}
    assert language.of_posting(row) == "de"
