"""What one application's folder holds.

Someone opens this folder to attach things to a form, so it shows only what
they would look for:

    resume.pdf   cover.pdf   notes.md

Everything those are built from (the LaTeX and HTML, the editable letter, the
saved tailoring) lives in `.work` inside it, one set per language. The three
files on top are copies of one language's set, whichever was made last.
"""

from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path

log = logging.getLogger(__name__)

WORK = ".work"
RESUME_PDF = "resume.pdf"
COVER_PDF = "cover.pdf"
NOTES = "notes.md"

# Says which language the files on top are in.
_SHOWN = "shown-language"

# Every name jobpipe gave a file when it kept them all side by side.
_OLD_NAME = re.compile(
    r"(resume|cover-letter)(\.[a-z]{2})?\.(md|html|tex|pdf|aux|log|out)"
    r"|NOTES(\.[a-z]{2})?\.md|tailoring(\.[a-z]{2})?\.json|photo\.(jpe?g|png)"
)


def suffix_for(language: str) -> str:
    """File-name suffix for a language. English keeps the plain names.

    Only inside `.work`, so that a job tailored in both languages keeps both
    sets rather than the second run overwriting the first.
    """
    return "" if not language or language == "en" else f".{language}"


def work_dir(directory: str | Path) -> Path:
    """Where the sources are, after moving an older folder's into it."""
    directory = Path(directory)
    work = directory / WORK
    if directory.is_dir() and not work.exists():
        _tidy(directory, work)
    return work


def _tidy(directory: Path, work: Path) -> None:
    """Bring a folder from before `.work` into this layout. Deletes nothing."""
    old = [p for p in directory.iterdir() if p.is_file() and _OLD_NAME.fullmatch(p.name)]
    if not old:
        return
    newest = max(old, key=lambda p: (p.suffix == ".pdf", p.stat().st_mtime))
    language = re.search(r"\.([a-z]{2})\.[a-z]+$", newest.name)
    work.mkdir()
    for path in old:
        name = path.name.replace("NOTES", "notes", 1)
        path.rename(work / name)
    publish(directory, language.group(1) if language else "en")


def shown_language(directory: str | Path) -> str:
    """The language of the files on top; "" when nothing was made yet."""
    try:
        return (work_dir(directory) / _SHOWN).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def publish(directory: Path, language: str, *, replace: bool = False) -> list[Path]:
    """Put one language's documents on top. Returns the paths written.

    `replace` also takes away what this language has no version of, so a new
    resume never sits beside a letter from an earlier run in another one.
    """
    work = directory / WORK
    sfx = suffix_for(language)
    written = []
    for source, name in (
        (f"resume{sfx}.pdf", RESUME_PDF),
        (f"cover-letter{sfx}.pdf", COVER_PDF),
        (f"notes{sfx}.md", NOTES),
    ):
        target = directory / name
        if (work / source).is_file():
            shutil.copyfile(work / source, target)
            written.append(target)
        elif replace:
            target.unlink(missing_ok=True)
    (work / _SHOWN).write_text((language or "en") + "\n", encoding="utf-8")
    return written
