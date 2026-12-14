"""Resume text without dashes.

A dash between words reads as machine-written, and one between dates or
numbers is several different characters that parsers do not agree on. So a
range is written out ("2.3 to 4.9 mm"), a dash used as punctuation becomes a
comma or a colon, and ordinary English compounds lose their hyphen
("cross platform").

What is left alone is spelling, not punctuation: names (ECU-TEST, U-Net,
scikit-learn), anything inside a link, and German compounds, where leaving
the hyphen out is a mistake an employer would notice.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

RANGE = {"en": "to", "de": "bis"}

_DASHES = "‐‑‒–—―−"
_DATE_END = r"(?:(?:19|20)\d\d|present|today|now|heute)"
# "Jan 2020 – Mar 2021", "Q3 2020 - Q1 2021", "2020–present".
_DATES = re.compile(
    rf"(?<=\b(?:19|20)\d\d)(?:\s+-{{1,2}}\s+|-|\s*[{_DASHES}]\s*)"
    rf"(?=(?:[^\W\d_]{{3,9}}\.?\s+|Q[1-4]\s+|\d{{1,2}}/)?{_DATE_END}\b)", re.I)
_YEARS = re.compile(r"\b((?:19|20)\d\d)-((?:19|20)\d\d)\b")
_NUMBERS = re.compile(rf"(?<=\d)\s*[{_DASHES[:-1]}]\s*(?=\d)")
# The same typed with a plain hyphen: "10-15%", "2.3-4.9 mm". Short numbers
# standing alone only, so never a phone number, a date or a version.
_PLAIN_NUMBERS = re.compile(
    r"(?<![\w.,/+-])([1-9]\d{0,2}|\d{1,3}[.,]\d+)-(\d{1,3}(?:[.,]\d+)?)(?=[\s%€$)]|[.,;:](?:\s|$)|$)")
_PUNCTUATION = re.compile(rf"[ \t]+(?:[{_DASHES[:-1]}]|-{{1,3}})\s+|\s*—\s*")
_COMPOUND = re.compile(r"(?<![\w-])[A-Za-z]{2,}(?:-[A-Za-z]{2,})+(?![\w-])")
_WORD = re.compile(r"[A-Z]?[a-z]+")
_LINK = re.compile(r"://|@|\w\.\w[\w.-]*/")

# Written as one word without their hyphen: prebuilt, nonlinear, cofounder.
_CLOSED = {"pre", "non", "re", "co"}
# Tools whose name is made of ordinary words.
_NAMES = frozenset({
    "scikit-learn", "docker-compose", "react-native", "spring-boot",
    "tree-sitter", "pre-commit", "vue-router", "objective-c",
    "wi-fi", "mercedes-benz", "rolls-royce", "coca-cola", "hewlett-packard",
})


def names_in(values: Iterable[str]) -> frozenset[str]:
    """Hyphenated names the resume itself gives away: one that is a whole
    skill ("ECU-TEST"), or part of a link (github.com/x/polars-can)."""
    found = set()
    for value in values:
        value = str(value or "").strip()
        if " " not in value:
            found.update(p.lower() for p in re.split(r"[/.:]+", value) if "-" in p)
    return frozenset(found)


def undash(
    text, language: str = "en", names: Iterable[str] = (), join: str = ", ",
    compounds: bool = True,
) -> str:
    """`text` without dashes. `join` replaces one used as punctuation: ", "
    in a sentence, ": " in a title. `compounds=False` is for an employer's or
    a school's name, which is spelled the way they spell it."""
    text = str(text or "")
    to = f" {RANGE.get(language, RANGE['en'])} "
    text = _DATES.sub(to, text)
    text = _YEARS.sub(rf"\1{to}\2", text)
    text = _NUMBERS.sub(to, text)
    text = _PLAIN_NUMBERS.sub(rf"\1{to}\2", text)
    text = _PUNCTUATION.sub(join, text.strip())
    text = re.sub(rf"[{_DASHES}]", "-", text)
    if language != "en" or not compounds:
        return text
    keep = _NAMES | frozenset(names)

    def compound(match: re.Match) -> str:
        word = match.group(0)
        parts = word.split("-")
        if word.lower() in keep or not all(
            _WORD.fullmatch(p) or (n == 0 and parts[1].islower())
            for n, p in enumerate(parts)
        ):
            return word
        if parts[0].lower() in _CLOSED:
            if parts[0].islower() and not parts[1].islower():
                return word  # non-English
            return parts[0] + parts[1].lower() + "".join(f" {p}" for p in parts[2:])
        return " ".join(parts)

    return "".join(
        piece if _LINK.search(piece) else _COMPOUND.sub(compound, piece)
        for piece in re.split(r"(\s+)", text)
    )
