"""Your details and stock answers, for filling forms."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .fieldmap import EEO


class ApplicantError(RuntimeError):
    pass


@dataclass
class Applicant:
    fields: dict = field(default_factory=dict)
    answers: dict = field(default_factory=dict)
    fill_eeo: bool = False
    # Your own files for "Zeugnisse" / "Other documents" uploads.
    documents: list = field(default_factory=list)

    def with_documents(self, attachments: dict) -> dict:
        """`attachments` plus your documents, for the upload fields asking for them."""
        if not self.documents:
            return attachments
        return {**attachments, "other_documents": list(self.documents)}

    def value_for(self, key: str) -> str | None:
        """The value to type into a field of this kind, or None to skip."""
        if key in EEO and not self.fill_eeo:
            return None
        value = self.fields.get(key)
        if value is None and key == "full_name":
            first, last = self.fields.get("first_name"), self.fields.get("last_name")
            if first and last:
                return f"{first} {last}"
        return str(value) if value is not None else None

    def answer_for(self, question: str) -> str | None:
        """Look up a free-text question in the answer bank.

        Matching is substring-based on a normalized question, so one entry
        covers the many phrasings of the same question.
        """
        from .fieldmap import normalize

        asked = normalize(question)
        if not asked:
            return None
        best = None
        for pattern, answer in self.answers.items():
            key = normalize(pattern)
            if key and key in asked:
                # Prefer the most specific match.
                if best is None or len(key) > len(best[0]):
                    best = (key, answer)
        return str(best[1]) if best else None


# Your details, as the Settings page shows them: key in `fields:`, label.
# Salary and start date are not among them: they change from job to job,
# so you type them on each form.
DETAILS: tuple[tuple[str, str], ...] = (
    ("first_name", "First name"), ("middle_name", "Middle or second first name"),
    ("last_name", "Last name"),
    ("email", "Email"), ("phone", "Phone"),
    ("address", "Street and number"), ("postal_code", "Postal code"),
    ("city", "City"), ("country", "Country"),
    ("location", "Location, as one line (e.g. Berlin, Germany)"),
    ("linkedin", "LinkedIn"), ("github", "GitHub"), ("portfolio", "Website"),
    ("current_title", "Current job title"), ("current_company", "Current employer"),
    ("years_experience", "Years of experience"),
    ("work_authorization", "Allowed to work here?"),
    ("sponsorship", "Need visa sponsorship?"),
    ("how_heard", "How did you hear about us?"), ("pronouns", "Pronouns"),
)


def details(path: str | Path) -> dict[str, str]:
    """Your details as saved, every key of DETAILS present."""
    try:
        fields = load(path).fields
    except ApplicantError:
        fields = {}
    return {key: "" if fields.get(key) is None else str(fields[key]) for key, _ in DETAILS}


def save_details(path: str | Path, values: dict) -> None:
    """Write your details into `fields:`, comments and other keys kept.

    An empty value removes the key, so nothing empty is typed into a form.
    """
    known = {key for key, _ in DETAILS}

    def change(data):
        fields = data.get("fields")
        if not isinstance(fields, dict):
            fields = data["fields"] = {}
        for key, value in values.items():
            if key not in known:
                continue
            value = " ".join(str(value or "").split())[:300]
            if value:
                fields[key] = as_text(value)
            elif key in fields:
                del fields[key]

    _rewrite(path, change)


def remember(path: str | Path, answers: dict[str, str]) -> None:
    """Add answers to the answer bank in applicant.yaml, comments kept.

    The question is the key, so the same question on another form is
    answered from here, without asking anyone.
    """
    def change(data):
        bank = data.get("answers")
        if not isinstance(bank, dict):
            bank = data["answers"] = {}
        for question, answer in answers.items():
            question, answer = " ".join(str(question).split()), str(answer).strip()
            if question and answer:
                bank[question[:200]] = as_text(answer)

    _rewrite(path, change)


def as_text(value: str):
    """`value` as YAML keeps it: quoted where a bare word would read back as
    something else ("No" as false, "0049…" as a number, "2024-01-01" as a date)."""
    if isinstance(yaml.safe_load(value), str):
        return value
    from ruamel.yaml.scalarstring import DoubleQuotedScalarString
    return DoubleQuotedScalarString(value)


def _rewrite(path: str | Path, change) -> None:
    """Load applicant.yaml keeping comments, apply `change`, write it atomically."""
    import os
    import tempfile
    from io import StringIO

    from ruamel.yaml import YAML

    p = Path(path)
    round_trip = YAML()
    round_trip.preserve_quotes = True
    data = round_trip.load(p.read_text(encoding="utf-8")) if p.exists() else None
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ApplicantError(f"{p} must be a YAML mapping.")
    change(data)
    out = StringIO()
    round_trip.dump(data, out)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(out.getvalue())
    os.chmod(tmp, p.stat().st_mode & 0o777 if p.exists() else 0o600)
    os.replace(tmp, p)


def load(path: str | Path) -> Applicant:
    p = Path(path)
    if not p.exists():
        raise ApplicantError(
            f"Applicant file not found at {p}. Copy applicant.example.yaml to {p} "
            "and fill in your details."
        )
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ApplicantError(f"{p} must be a YAML mapping.")

    fields = data.get("fields") or {}
    if not isinstance(fields, dict):
        raise ApplicantError(f"{p}: `fields` must be a mapping.")
    answers = data.get("answers") or {}
    if not isinstance(answers, dict):
        raise ApplicantError(f"{p}: `answers` must be a mapping.")

    from . import documents

    return Applicant(
        fields=fields,
        answers=answers,
        fill_eeo=bool(data.get("fill_self_identification", False)),
        documents=documents.listed(p),
    )
