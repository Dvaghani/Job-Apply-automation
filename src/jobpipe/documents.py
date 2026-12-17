"""Your own documents to attach to applications: an Arbeitszeugnis,
certificates, transcripts. Uploaded once on the Settings page, kept in a
private `documents/` folder next to applicant.yaml (gitignored), and
attached wherever a form asks for "Zeugnisse", "Weitere Dokumente" or
"Other documents".
"""

from __future__ import annotations

import os
from pathlib import Path

ALLOWED = {".pdf", ".doc", ".docx", ".odt", ".jpg", ".jpeg", ".png"}
MAX_BYTES = 10 * 1024 * 1024  # what most portals accept per file
MAX_FILES = 10

TYPES = {
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
}


class DocumentError(ValueError):
    """The file was refused; nothing was saved."""


def folder(applicant_path: str | Path) -> Path:
    return Path(applicant_path).resolve().parent / "documents"


def listed(applicant_path: str | Path) -> list[Path]:
    """Your documents, by name."""
    where = folder(applicant_path)
    if not where.is_dir():
        return []
    return sorted((p for p in where.iterdir()
                   if p.is_file() and p.suffix.lower() in ALLOWED),
                  key=lambda p: p.name.lower())


def safe_name(name: str) -> str:
    """A plain file name: no folders, no hidden files, umlauts kept."""
    base = Path(str(name).replace("\\", "/")).name.strip().lstrip(".")
    keep = "".join(c if (c.isalnum() or c in " ._-()") else "_" for c in base)
    return " ".join(keep.split())[:120]


def save(applicant_path: str | Path, name: str, data: bytes) -> Path:
    clean = safe_name(name)
    suffix = Path(clean).suffix.lower()
    if not clean or suffix not in ALLOWED:
        raise DocumentError("Only PDF, Word, ODT, JPG or PNG files.")
    if not data:
        raise DocumentError("That file is empty.")
    if len(data) > MAX_BYTES:
        raise DocumentError("Files over 10 MB are refused by most portals.")
    existing = {p.name for p in listed(applicant_path)}
    if clean not in existing and len(existing) >= MAX_FILES:
        raise DocumentError(f"At most {MAX_FILES} documents.")
    where = folder(applicant_path)
    where.mkdir(mode=0o700, exist_ok=True)
    path = where / clean
    temp = where / f".{clean}.part"
    temp.write_bytes(data)
    os.chmod(temp, 0o600)
    os.replace(temp, path)
    return path


def find(applicant_path: str | Path, name: str) -> Path | None:
    """One of your documents by its exact name, or None."""
    return next((p for p in listed(applicant_path) if p.name == name), None)


def remove(applicant_path: str | Path, name: str) -> bool:
    path = find(applicant_path, name)
    if path is None:
        return False
    path.unlink()
    return True
