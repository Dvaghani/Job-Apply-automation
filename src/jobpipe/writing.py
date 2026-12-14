"""How generated documents should sound: tone, instructions, and stories.

All style rules live here rather than in ``tailor.SYSTEM`` (which holds only
truth and structure rules). The default is built in and needs no input: plain,
specific, human writing with none of the stock phrases that make a cover
letter sound generated. Choosing tone ``"none"`` turns off every built-in
style rule; choosing ``"custom"`` or adding a system prompt overrides the
built-in style rules wherever they conflict, never the truth rules.

On top of tone, the user may add, in Settings:

- a **system prompt** — their own standing instructions ("short sentences",
  "never say passionate", "sound like me on a good day"), and
- **stories** — real anecdotes in their own words that the model may draw
  on, so a letter can say something only this candidate could say.

Each of the two carries a scope — cover letter only, resume only, both, or
none (kept on disk for later, not sent to the model) — because a story that
belongs in a letter does not belong in a resume bullet, and a resume rule
("one number per bullet") is not a letter rule. The scope is stated to the
model explicitly; the two documents are written in one call, so without it
an instruction meant for one leaks into the other.

Stored as JSON beside the config (``writing.json`` by default, gitignored):
it is personal, and it is edited from a page, not by hand.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

log = logging.getLogger(__name__)

SCOPES = ("both", "cover", "resume", "none")

# Tone presets. "natural" is the default and the one that needs no input.
# "custom" and "none" live here too so the Settings UI can iterate TONES.
TONES = {
    "natural": (
        "Natural and human, like the candidate wrote it themselves on a "
        "good day. Short, plain sentences. Specific over impressive."
    ),
    "professional": "Polished and professional, but still plain and specific.",
    "warm": "Warm and personable, without gushing. A person, not a brochure.",
    "confident": "Direct and confident. State results plainly; no hedging.",
    "concise": "As short as it can be while saying something concrete.",
    "custom": "Describe the tone yourself.",
    "none": "No tone guidance and no built-in writing rules.",
}

# Built-in style rules applied with every preset tone (and below a custom
# tone, where the custom tone takes priority on conflicts). Omitted when
# tone is "none".
DEFAULT_RULES = """Write like a person, not like a template:
- Plain, direct, confident sentences; active voice, no superlatives.
- No clichés or stock phrases: "dynamic team", "hit the ground running",
  "proven track record", "results-driven", "synergy", "leverage" (as a
  verb), "delve", "furthermore", "moreover", "in today's fast-paced world".
- Vary sentence length. A short sentence after a long one sounds human.
- Prefer concrete detail (what was built, for whom, what changed) over
  adjectives about yourself."""

# Built-in cover-letter-only style rules. Sent alongside DEFAULT_RULES when
# writing a cover letter, and omitted on resume-only runs or when tone is
# "none".
COVER_LETTER_RULES = """Cover-letter style (apply ONLY to the cover letter):
- Never open with "I am writing to apply", "I am excited/passionate/thrilled",
  or a sentence about how the candidate found the posting.
- No filler claims like "I believe I would be a great fit".
- First person; do not repeat the posting's wording back at it."""


@dataclass
class WritingSettings:
    tone: str = "natural"
    system_prompt: str = ""
    system_prompt_scope: str = "both"
    stories: str = ""
    stories_scope: str = "cover"
    custom_tone: str = ""

    def normalized(self) -> "WritingSettings":
        return WritingSettings(
            tone=self.tone if self.tone in TONES else "natural",
            system_prompt=(self.system_prompt or "").strip(),
            system_prompt_scope=(
                self.system_prompt_scope if self.system_prompt_scope in SCOPES else "both"
            ),
            stories=(self.stories or "").strip(),
            stories_scope=self.stories_scope if self.stories_scope in SCOPES else "cover",
            custom_tone=(self.custom_tone or "").strip(),
        )


def _atomic_write_bytes(
    path: Path, payload: bytes, *, mode_from: Path | None = None
) -> None:
    if path.parent and str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    tmp = Path(tmp_name)
    try:
        try:
            handle = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            handle.write(payload)
        source = mode_from if mode_from is not None and mode_from.exists() else path
        if source.exists():
            shutil.copymode(source, tmp)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _backup(file: Path) -> None:
    """Keep an unreadable or unparseable file aside before anything overwrites it."""
    backup = file.with_suffix(file.suffix + ".bak")
    try:
        raw = file.read_bytes()
    except OSError:
        # Unreadable (e.g. chmod 000): renaming preserves inode, bytes and mode.
        try:
            os.replace(file, backup)
        except OSError as exc:
            log.warning("could not back up %s: %s", file, exc)
        return
    try:
        _atomic_write_bytes(backup, raw, mode_from=file)
    except OSError as exc:
        log.warning("could not back up %s: %s", file, exc)


def _read_dict(file: Path) -> dict | None:
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def load(path: str | Path = "writing.json") -> WritingSettings:
    file = Path(path)
    if not file.exists():
        return WritingSettings()
    data = _read_dict(file)
    if data is None:
        log.warning("%s could not be read or parsed; backing up to .bak", file)
        _backup(file)
        return WritingSettings()
    known = {f for f in WritingSettings.__dataclass_fields__}
    return WritingSettings(
        **{k: str(v) for k, v in data.items() if k in known and v is not None}
    ).normalized()


def save(path: str | Path, settings: WritingSettings) -> WritingSettings:
    settings = settings.normalized()
    file = Path(path)
    if file.exists() and _read_dict(file) is None:
        _backup(file)
    payload = (json.dumps(asdict(settings), indent=2, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )
    _atomic_write_bytes(file, payload)
    return settings


def _applies(scope: str, target: str) -> bool:
    return scope != "none" and (scope == "both" or scope == target)


def prompt_block(settings: WritingSettings, *, cover_letter: bool = True) -> str:
    """The writing instructions to hand the model, scopes spelled out.

    With default settings this is non-empty (the tone preset and built-in
    style rules apply so a user who never opens Settings still gets human
    writing). Resume-only runs (``cover_letter=False``) omit cover-letter-only
    style rules. A custom tone or the candidate's own system prompt takes
    priority over the built-in style rules, never over the fact rules.
    Returns "" when tone is "none" and no prompt or stories apply.
    """
    s = settings.normalized()
    parts: list[str] = []

    if s.tone != "none":
        # Blank custom tone falls back to "natural" at prompt time while
        # keeping tone="custom" stored so the UI stays on the custom input.
        if s.tone == "custom" and s.custom_tone:
            parts.append(
                f"Tone: {s.custom_tone}\n"
                "This is the candidate's chosen tone. It takes priority "
                "wherever it conflicts with the general style rules below, "
                "but never over the rules about facts."
            )
        else:
            tone_text = TONES["natural"] if s.tone == "custom" else TONES[s.tone]
            parts.append(f"Tone: {tone_text}")
        parts.append(DEFAULT_RULES)
        if cover_letter:
            parts.append(COVER_LETTER_RULES)

    if (
        s.system_prompt
        and s.system_prompt_scope != "none"
        and (cover_letter or s.system_prompt_scope != "cover")
    ):
        where = {
            "both": "Apply these to BOTH the resume text and the cover letter",
            "cover": "Apply these ONLY to the cover letter, not to resume bullets",
            "resume": "Apply these ONLY to the resume text, not to the cover letter",
        }[s.system_prompt_scope]
        parts.append(
            f"The candidate's own instructions. {where}. "
            "They take priority over any general style rules wherever they "
            "conflict, but never over the rules about facts:\n"
            f"{s.system_prompt}"
        )

    if (
        s.stories
        and s.stories_scope != "none"
        and (cover_letter or s.stories_scope != "cover")
    ):
        where = {
            "both": "You may draw on these for both the resume and the cover letter",
            "cover": "Draw on these ONLY in the cover letter; keep them out of "
                     "the resume bullets",
            "resume": "Draw on these ONLY in the resume text; keep them out of "
                      "the cover letter",
        }[s.stories_scope]
        parts.append(
            f"<stories>\n{s.stories}\n</stories>\n"
            f"These are the candidate's own stories, in their words. {where}. "
            "Use at most one, only where it genuinely fits this posting, and "
            "retell it briefly in the candidate's voice rather than copying "
            "it. They are source material like the master resume: you may "
            "use what they state, and nothing beyond it."
        )

    if not parts:
        return ""
    return (
        "<writing_instructions>\n"
        + "\n\n".join(parts)
        + "\n</writing_instructions>"
    )


def allowed_context(settings: WritingSettings) -> str:
    """Text verification may treat as legitimate source material.

    A story can name a tool or a number the master resume does not; without
    this, using the user's own story would be flagged as fabrication. Text
    with scope "none" is never sent to the model and is excluded so unused
    notes cannot mask a fabrication; custom_tone is a style instruction
    rather than a factual source and is never included either.
    """
    s = settings.normalized()
    parts = []
    if s.stories and s.stories_scope != "none":
        parts.append(s.stories)
    if s.system_prompt and s.system_prompt_scope != "none":
        parts.append(s.system_prompt)
    return " ".join(parts)
