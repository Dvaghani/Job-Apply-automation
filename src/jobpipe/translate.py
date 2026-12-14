"""A German master resume, made from the English one.

Tailoring in German needs a German master: the sections copied from the
master verbatim (projects, education, languages) are never rewritten by the
model, so tailoring from the English master gives a half-English resume.
Writing that file by hand used to be the only way to get one.

Here the model translates the English master once, string by string. Only
text a reader sees is sent — summaries, titles, bullets, skill group names.
Names, dates, URLs, contact details and tool keywords are never sent, so they
cannot change. The result is an ordinary `resume.de.json` that can be edited
like any other, and is marked as made from the English one: a hand-written
German master carries no such mark and is never replaced automatically.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
from pathlib import Path

from pydantic import BaseModel, Field

from .config import ConfigError

log = logging.getLogger(__name__)

LANGUAGES = {"de": "German"}

# Keys whose string values are prose a reader sees.
_TEXT_KEYS = {
    "label", "summary", "position", "highlights", "description", "score",
    "fluency", "language", "title", "courses", "roles", "address", "country",
    "region", "location",
}
# `name` is a proper noun (employer, school, person) except in these lists.
_NAME_IN = {"skills", "interests", "highlightGroups", "projects", "awards"}
# `keywords` are tool names everywhere but here.
_KEYWORDS_IN = {"interests"}

# Written where an employer's name would be, but not a name.
_NO_EMPLOYER = re.compile(r"self[- ]?employed|freelance(r)?", re.I)

_MARK = "translatedFrom"

SYSTEM = """You translate a software engineer's resume from English into \
{language}, the way a {language} Lebenslauf is written.

You get a JSON list of strings. Return the translations as a list of exactly \
the same length, in the same order: item n of your list is item n translated. \
Never merge, split, drop or add items.

- Translate, do not improve. Every fact, number, metric and date stays as it \
is. Add nothing, leave nothing out.
- Keep proper nouns, company, product, university and degree names \
(M.Sc., B.E.), programming languages, tools, standards and acronyms exactly \
as written.
- Keep the English technical terms German engineers use themselves \
(Embedded, Machine Learning, Pipeline, Deployment, CI/CD) rather than forcing \
a translation.
- Bullets in German resume style: noun phrases ("Entwicklung eines …") or \
the past tense, no "ich".
- Language levels: Native -> Muttersprache, Fluent -> fließend, Basic -> \
Grundkenntnisse; CEFR levels (A1–C2) unchanged.
- A string that needs no translation (a name, an acronym) comes back \
unchanged."""


class TranslateError(RuntimeError):
    pass


class _Translated(BaseModel):
    texts: list[str] = Field(
        default_factory=list,
        description="One translation per input string, same order, same count",
    )


# -- what gets translated ---------------------------------------------------

def _wanted(path: tuple, text: str = "") -> bool:
    keys = [p for p in path if isinstance(p, str)]
    if not keys:
        return False
    key = keys[-1]
    if key in _TEXT_KEYS:
        return True
    owner = keys[-2] if len(keys) > 1 else ""
    if key == "name":
        return owner in _NAME_IN or (owner == "work" and bool(_NO_EMPLOYER.fullmatch(text.strip())))
    if key == "keywords":
        return owner in _KEYWORDS_IN
    return False


def _translatable(text) -> bool:
    if not isinstance(text, str) or not re.search(r"[^\W\d_]", text):
        return False
    stripped = text.strip()
    return not re.match(r"^(https?://|www\.)\S+$|^\S+@\S+$", stripped)


def collect(resume: dict) -> list[tuple[tuple, str]]:
    """Every (path, text) the translation covers."""
    out = []

    def walk(node, path):
        if isinstance(node, dict):
            for key, value in node.items():
                if path == () and key == "meta":
                    continue
                walk(value, path + (key,))
        elif isinstance(node, list):
            for i, value in enumerate(node):
                walk(value, path + (i,))
        elif _translatable(node) and _wanted(path, node):
            out.append((path, node))

    walk(resume, ())
    return out


def _put(data, path: tuple, value: str) -> None:
    for step in path[:-1]:
        data = data[step]
    data[path[-1]] = value


def source_hash(resume: dict) -> str:
    """Changes when the text a translation covers changes, and only then.

    Saving a website touches both masters; that must not make the German
    one look out of date.
    """
    texts = json.dumps(collect(resume), ensure_ascii=False, default=list)
    return hashlib.sha256(texts.encode("utf-8")).hexdigest()[:16]


_NUMBER = re.compile(r"\d+")


def _numbers_kept(original: str, translated: str) -> bool:
    # "1.5" and "1,5" both give {1, 5}: German decimal commas are fine.
    return set(_NUMBER.findall(original)) <= set(_NUMBER.findall(translated))


# -- translating ----------------------------------------------------------------

def translate_resume(backend, resume: dict, language: str = "de") -> tuple[dict, list[str]]:
    """The resume with its visible text in `language`.

    Returns the new resume and the strings kept in English because their
    translation lost or changed a number — a resume must not gain a metric
    in translation.
    """
    if language not in LANGUAGES:
        raise TranslateError(f"Cannot make a {language} resume; only {', '.join(LANGUAGES)}.")
    slots = collect(resume)
    result = copy.deepcopy(resume)
    if not slots:
        return result, []
    originals = [text for _, text in slots]
    system = SYSTEM.format(language=LANGUAGES[language])

    translated = None
    note = ""
    for _ in range(2):
        prompt = (
            f"{note}Translate these {len(originals)} strings into "
            f"{LANGUAGES[language]}:\n\n"
            + json.dumps(originals, ensure_ascii=False, indent=1)
        )
        reply = backend.complete(system, prompt, _Translated, max_tokens=16000)
        texts = [str(t) for t in (reply.texts or [])]
        if len(texts) == len(originals):
            translated = texts
            break
        note = (
            f"Your last answer had {len(texts)} strings for {len(originals)} "
            "inputs. Return exactly one per input.\n\n"
        )
    if translated is None:
        raise TranslateError(
            "The model did not return one translation per line of the resume. "
            "Try again, or pick another model in Settings."
        )

    kept = []
    for (path, original), text in zip(slots, translated):
        text = text.strip()
        if not text or not _numbers_kept(original, text):
            kept.append(original)
            continue
        _put(result, path, text)
    if kept:
        log.warning("kept %d line(s) in English because a number changed: %s",
                    len(kept), kept)
    return result, kept


# -- the file -----------------------------------------------------------------

def master_path(config, language: str) -> Path:
    """Where the master for `language` is, or would be made."""
    explicit = (getattr(config, "resume_paths", None) or {}).get(language)
    if explicit:
        return Path(explicit)
    base = Path(config.resume_path)
    return base.parent / f"{base.stem}.{language}{base.suffix}"


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TranslateError(f"Could not read {path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise TranslateError(f"{path.name} is not a resume")
    return data


def status(config, language: str = "de") -> dict:
    """For the Profile page: is there one, was it made from English, is it current."""
    path = master_path(config, language)
    english = Path(config.resume_path)
    info = {"language": language, "path": str(path), "file": path.name,
            "exists": path.exists(), "translated": False, "stale": False}
    if not path.exists():
        return info
    try:
        data = _read(path)
        meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
        info["translated"] = bool(meta.get(_MARK))
        if info["translated"] and english.exists():
            info["stale"] = meta.get("sourceHash") != source_hash(_read(english))
    except TranslateError:
        pass
    return info


def create_master(config, backend, language: str = "de") -> dict:
    """Translate the English master into `language` and save it.

    An existing file is kept as `.bak` first, as uploading a new resume does.
    """
    from .onboarding import _atomic_write

    english = Path(config.resume_path)
    if not english.exists():
        raise TranslateError("Upload your resume first: there is no English one to translate.")
    source = _read(english)
    translated, kept = translate_resume(backend, source, language)
    meta = dict(translated.get("meta") or {}) if isinstance(translated.get("meta"), dict) else {}
    meta.update({_MARK: english.name, "sourceHash": source_hash(source),
                 "language": language})
    translated["meta"] = meta

    path = master_path(config, language)
    if path.exists():
        _atomic_write(path.with_suffix(path.suffix + ".bak"), path.read_bytes(),
                      mode_from=path)
    _atomic_write(path, json.dumps(translated, indent=2, ensure_ascii=False) + "\n")
    log.info("wrote %s, translated from %s", path, english.name)
    return {"path": str(path), "file": path.name, "kept_in_english": kept}


def ensure_master(config, language: str, backend=None) -> str:
    """The master to tailor from in `language`, making it if need be.

    English needs nothing. A German master that is missing, or was made from
    an English one that has changed since, is translated again — if a
    backend is given. A hand-written one is used as it is.
    """
    if not language or language == "en":
        return config.resume_path
    info = status(config, language)
    if info["exists"] and not info["stale"]:
        return info["path"]
    if backend is None:
        if info["exists"]:
            return info["path"]  # out of date, but no model to redo it with
        return config.resume_for(language)  # raises, saying what is missing
    if language not in LANGUAGES:
        return config.resume_for(language)
    log.info("%s %s resume from %s", "updating the" if info["exists"] else "making a",
             LANGUAGES[language], Path(config.resume_path).name)
    try:
        return create_master(config, backend, language)["path"]
    except TranslateError as exc:
        if info["exists"]:
            log.warning("could not update %s, using it as it is: %s", info["file"], exc)
            return info["path"]
        raise ConfigError(f"No {language} master resume, and making one failed: {exc}") from exc


def master_or_english(config, language: str) -> str:
    """For what only needs contact details or vocabulary: never fails for want
    of a German master, and never calls a model."""
    try:
        return config.resume_for(language)
    except ConfigError:
        return config.resume_path
