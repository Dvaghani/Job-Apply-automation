"""Which language a posting is written in: German or English.

A batch of approved jobs mixes both, and each should get its resume and
letter in the posting's own language. No model is asked: counting the
commonest short words of each language is enough for a job ad, which is long,
and costs nothing.
"""

from __future__ import annotations

import re

AUTO = "auto"
LANGUAGES = ("en", "de")

# Short words that are frequent in one language and rare in the other.
_GERMAN = frozenset(
    "und der die das mit für wir sie ihre ihr ist sind ein eine einen einem bei "
    "zu zur zum von auf als auch oder sowie wenn nach über unser unsere unseren "
    "deine dein du dich dir uns werden wird haben hast kenntnisse erfahrung "
    "aufgaben profil bieten idealerweise bereich bewerbung".split()
)
_ENGLISH = frozenset(
    "the and with for we you your our is are a an to of in on at as or if "
    "will be have has this that from experience skills team role about what "
    "who join".split()
)
_WORD = re.compile(r"[a-zäöüß]+")
# Below this many telling words, the text says too little to decide on.
_ENOUGH = 8


def detect(text: str, default: str = "en") -> str:
    """"de" or "en" for `text`, or `default` when it is too short to tell."""
    german = english = 0
    for word in _WORD.findall((text or "").lower()):
        if word in _GERMAN:
            german += 1
        elif word in _ENGLISH:
            english += 1
    if german + english < _ENOUGH:
        return default
    return "de" if german > english else "en"


def of_posting(row, default: str = "en") -> str:
    """The language a job's posting is written in."""
    return detect(f"{row['title'] or ''}\n{row['description'] or ''}", default)
