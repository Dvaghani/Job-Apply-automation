"""Classify a form field into a canonical key.

Pure logic, no browser — which is the point. Field matching is where an
autofiller is actually right or wrong, so it stays testable in isolation.
"""

from __future__ import annotations

import re

# Fields we will fill from your applicant file.
FILLABLE = {
    "first_name", "middle_name", "last_name", "full_name", "preferred_name", "email",
    "phone", "location", "address", "postal_code", "city", "country", "linkedin", "github", "portfolio",
    "current_company", "current_title", "resume", "cover_letter", "other_documents",
    "work_authorization", "sponsorship", "years_experience",
    "salary_expectation", "start_date", "how_heard", "pronouns",
}

# Voluntary self-identification. Never filled unless you opt in: these are
# yours to answer or decline, and a bot guessing them is not acceptable.
EEO = {"gender", "race", "ethnicity", "veteran_status", "disability_status"}

# Credentials. Never filled, and there is no opt-in for them. Plenty of
# employers put "create an account" in front of the form; signing up is
# yours to do. A tool that types a password is a tool that stores one.
CREDENTIAL = {"password"}

# First match wins, so order is the specification. More specific patterns
# must precede the general ones they would otherwise be swallowed by —
# "current company" before "company", "first name" before "name".
PATTERNS: list[tuple[str, str]] = [
    # First, ahead of everything: a password must be recognized as one even
    # on a form that labels it oddly, so it can be refused rather than
    # falling through to the answer bank.
    ("password",
     r"\bpass[\s_-]*word\b|\bpasswort\b|\bkennwort\b|\bpasscode\b"
     r"|\bpass[\s_-]*phrase\b"),

    # Before first name: "2. Vorname" is a second first name, not yours twice.
    ("middle_name", r"\bmiddle[\s_-]*names?\b|\b(2|zweiter|weitere)[\s_-]*vornamen?\b"
                    r"|\bsecond[\s_-]*(first[\s_-]*)?name\b|\bother[\s_-]*names?\b"),
    ("first_name", r"\bfirst[\s_-]*name\b|\bgiven[\s_-]*name\b|\bfname\b|\bforename\b"
                   r"|\bvorname\b"),
    ("last_name", r"\blast[\s_-]*name\b|\bsurname\b|\bfamily[\s_-]*name\b|\blname\b"
                  r"|\bnachname\b|\bfamilienname\b"),
    ("preferred_name", r"\bpreferred[\s_-]*(first[\s_-]*)?name\b|\bnickname\b"),
    ("email", r"\be[\s_-]?mail\b"),
    ("phone", r"\bphone\b|\bmobile\b|\btelephone\b|\bcell\b|\btelefon\w*\b|\bhandy\b"
              r"|\bmobilnummer\b"),

    ("linkedin", r"\blinked[\s_-]?in\b"),
    ("github", r"\bgit[\s_-]?hub\b"),
    ("portfolio", r"\bportfolio\b|\bpersonal[\s_-]*(web)?site\b|\bwebsite\b|\bweb[\s_-]*site\b"),

    ("cover_letter", r"\bcover[\s_-]*letter\b|\b(an|motivations|begleit)schreiben\b"),
    ("resume", r"\bresum\w*\b|\bcv\b|\bc\.v\.\b|\blebenslauf\b"),
    # Your own documents: references, certificates, "anything else".
    ("other_documents",
     r"\b(arbeits|abschluss|schul|hochschul)?zeugniss?e?\b|\bzertifikate?\b|\bnachweise\b"
     r"|\b(weitere|sonstige|zusätzliche|zus tzliche)[\s_-]*(dokumente|unterlagen|anlagen|dateien)\b"
     r"|\banlagen\b|\banh(ä|a|ae| )nge\b|\b(other|additional|supporting|further)[\s_-]*(documents?|files?|attachments?)\b"
     r"|\bcertificates?\b|\btranscripts?\b|\breference[\s_-]*letters?\b"),

    # Sponsorship first: "require sponsorship to work" also contains "work".
    ("sponsorship", r"\bsponsor\w*\b|\bvisa[\s_-]*support\b"),
    ("work_authorization",
     r"\bauthoriz\w*\b|\bauthoris\w*\b|\blegally\b|\bright[\s_-]*to[\s_-]*work\b"
     r"|\bwork[\s_-]*permit\b|\beligible[\s_-]*to[\s_-]*work\b"),

    ("years_experience",
     r"\byears?\b.{0,20}\bexperience\b|\bhow[\s_-]*many[\s_-]*years\b|\byoe\b"),
    ("salary_expectation",
     r"\bsalary\b|\bcompensation\b|\bexpected[\s_-]*(pay|comp\w*)\b|\bdesired[\s_-]*pay\b"),
    ("start_date",
     r"\bstart[\s_-]*date\b|\bavailab\w*[\s_-]*(to[\s_-]*start|date)\b|\bnotice[\s_-]*period\b"),
    ("how_heard", r"\bhow[\s_-]*did[\s_-]*you[\s_-]*hear\b|\breferr?al[\s_-]*source\b|\bsource\b"),

    ("current_company", r"\bcurrent[\s_-]*(company|employer)\b|\bemployer\b|\bcompany\b"),
    ("current_title", r"\bcurrent[\s_-]*(title|role|position)\b|\bjob[\s_-]*title\b|\btitle\b"),

    ("pronouns", r"\bpronouns?\b"),

    ("location", r"\blocation\b|\bwhere[\s_-]*are[\s_-]*you\b|\bbased\b"),
    # Postal code first: "PLZ / Ort" is a postal code box more often than a city one.
    ("postal_code", r"\bpostal\b|\bzip\b|\bpost[\s_-]*code\b|\bplz\b|\bpostleitzahl\b"),
    ("city", r"\bcity\b|\btown\b|\bwohnort\b|\bort\b|\bstadt\b"),
    ("country", r"\bcountry\b|\bland\b"),
    ("address", r"\baddress\b|\bstreet\b|\bstra(ss|ß| )e\b|\banschrift\b|\badresse\b"),

    # Self-ID, detected so it can be deliberately skipped.
    ("gender", r"\bgender\b|\bsex\b"),
    ("ethnicity", r"\bethnic\w*\b|\bhispanic\b|\blatino\b"),
    ("race", r"\brace\b|\bracial\b"),
    ("veteran_status", r"\bveteran\b|\bmilitary\b|\bprotected[\s_-]*veteran\b"),
    ("disability_status", r"\bdisabilit\w*\b|\bdisabled\b"),

    # Last: a bare "name" only after every qualified name has been tried.
    ("full_name", r"\bfull[\s_-]*name\b|\byour[\s_-]*name\b|^name$|\bname\b"),
]

COMPILED = [(key, re.compile(pattern)) for key, pattern in PATTERNS]

_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def normalize(text: str) -> str:
    """Lowercase and reduce punctuation to single spaces."""
    return _NON_ALNUM.sub(" ", (text or "").lower()).strip()


def classify(
    label: str = "",
    name: str = "",
    placeholder: str = "",
    aria_label: str = "",
    field_type: str = "",
) -> str | None:
    """Return the canonical key for a field, or None if unrecognized.

    The visible label is the strongest signal and is tried alone first —
    a `name` attribute like "cand_email_2" shouldn't outvote a label
    reading "Current company".
    """
    if field_type == "file":
        # A file input's label is often just "Attach"; resume is the
        # overwhelmingly common case, so fall through to patterns and
        # default to resume only if nothing matches.
        matched = _match(" ".join([label, aria_label, name, placeholder]))
        return matched if matched in {"resume", "cover_letter", "other_documents"} else "resume"

    for candidate in (label, aria_label, placeholder, name):
        if not candidate:
            continue
        matched = _match(candidate)
        if matched:
            return matched
    return None


def _match(text: str) -> str | None:
    normalized = normalize(text)
    if not normalized:
        return None
    for key, pattern in COMPILED:
        if pattern.search(normalized):
            return key
    return None


def is_eeo(key: str | None) -> bool:
    return key in EEO


def is_credential(key: str | None, field_type: str = "") -> bool:
    """True for anything that authenticates you rather than describes you.

    Type first: `type="password"` is the browser's own declaration and no
    wording can disguise it. The key is the fallback for a form that uses a
    plain text input for a passcode.
    """
    return field_type == "password" or key in CREDENTIAL
