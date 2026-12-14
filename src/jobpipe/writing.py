"""How generated documents should sound: tone, instructions, and stories.

The default is built in and needs no input: plain, specific, human writing
with none of the stock phrases that make a cover letter sound generated.
On top of that the user may add, in Settings:

- a **system prompt** — their own standing instructions ("short sentences",
  "never say passionate", "sound like me on a good day"), and
- **stories** — real anecdotes in their own words that the model may draw
  on, so a letter can say something only this candidate could say.

Each of the two carries a scope — cover letter only, resume only, or both —
because a story that belongs in a letter does not belong in a resume bullet,
and a resume rule ("one number per bullet") is not a letter rule. The scope
is stated to the model explicitly; the two documents are written in one
call, so without it an instruction meant for one leaks into the other.

Stored as JSON beside the config (``writing.json`` by default, gitignored):
it is personal, and it is edited from a page, not by hand.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

SCOPES = ("both", "cover", "resume")

# Tone presets. "natural" is the default and the one that needs no input.
TONES = {
    "natural": (
        "Natural and human, like the candidate wrote it themselves on a "
        "good day. Short, plain sentences. Specific over impressive."
    ),
    "professional": "Polished and professional, but still plain and specific.",
    "warm": "Warm and personable, without gushing. A person, not a brochure.",
    "confident": "Direct and confident. State results plainly; no hedging.",
    "concise": "As short as it can be while saying something concrete.",
}

# The built-in anti-robot rules. These apply even when the user has written
# nothing in Settings — that is the point: no input required.
DEFAULT_RULES = """Write like a person, not like a template:
- No stock phrases: "I am excited/passionate/thrilled", "dynamic team",
  "hit the ground running", "proven track record", "results-driven",
  "synergy", "leverage" (as a verb), "delve", "furthermore", "moreover",
  "in today's fast-paced world", "I believe I would be a great fit".
- Vary sentence length. A short sentence after a long one sounds human.
- Prefer concrete detail (what was built, for whom, what changed) over
  adjectives about yourself.
- Do not repeat the posting's wording back at it, and do not paste resume
  bullets into the cover letter.
- First person, active voice, no superlatives you cannot prove."""


@dataclass
class WritingSettings:
    tone: str = "natural"
    system_prompt: str = ""
    system_prompt_scope: str = "both"
    stories: str = ""
    stories_scope: str = "cover"

    def normalized(self) -> "WritingSettings":
        return WritingSettings(
            tone=self.tone if self.tone in TONES else "natural",
            system_prompt=(self.system_prompt or "").strip(),
            system_prompt_scope=(
                self.system_prompt_scope if self.system_prompt_scope in SCOPES else "both"
            ),
            stories=(self.stories or "").strip(),
            stories_scope=self.stories_scope if self.stories_scope in SCOPES else "cover",
        )


def load(path: str | Path = "writing.json") -> WritingSettings:
    file = Path(path)
    if not file.exists():
        return WritingSettings()
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return WritingSettings()
    if not isinstance(data, dict):
        return WritingSettings()
    known = {f for f in WritingSettings.__dataclass_fields__}
    return WritingSettings(
        **{k: str(v) for k, v in data.items() if k in known and v is not None}
    ).normalized()


def save(path: str | Path, settings: WritingSettings) -> WritingSettings:
    settings = settings.normalized()
    file = Path(path)
    if file.parent and str(file.parent) not in ("", "."):
        file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(
        json.dumps(asdict(settings), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return settings


def _applies(scope: str, target: str) -> bool:
    return scope == "both" or scope == target


def prompt_block(settings: WritingSettings, *, cover_letter: bool = True) -> str:
    """The writing instructions to hand the model, scopes spelled out.

    Always non-empty: the tone preset and the anti-robot rules apply by
    default, so a user who never opens Settings still gets human writing.
    """
    s = settings.normalized()
    lines = [
        "<writing_instructions>",
        f"Tone: {TONES[s.tone]}",
        "",
        DEFAULT_RULES,
    ]
    if s.system_prompt:
        where = {
            "both": "Apply these to BOTH the resume text and the cover letter",
            "cover": "Apply these ONLY to the cover letter, not to resume bullets",
            "resume": "Apply these ONLY to the resume text, not to the cover letter",
        }[s.system_prompt_scope]
        if cover_letter or s.system_prompt_scope != "cover":
            lines += ["", f"The candidate's own instructions. {where}:",
                      s.system_prompt]
    if s.stories and (cover_letter or s.stories_scope != "cover"):
        where = {
            "both": "You may draw on these for both the resume and the cover letter",
            "cover": "Draw on these ONLY in the cover letter; keep them out of "
                     "the resume bullets",
            "resume": "Draw on these ONLY in the resume text; keep them out of "
                      "the cover letter",
        }[s.stories_scope]
        lines += [
            "",
            f"<stories>\n{s.stories}\n</stories>",
            f"These are the candidate's own stories, in their words. {where}. "
            "Use at most one, only where it genuinely fits this posting, and "
            "retell it briefly in the candidate's voice rather than copying "
            "it. They are source material like the master resume: you may "
            "use what they state, and nothing beyond it.",
        ]
    lines.append("</writing_instructions>")
    return "\n".join(lines)


def allowed_context(settings: WritingSettings) -> str:
    """Text verification may treat as legitimate source material.

    A story can name a tool or a number the master resume does not; without
    this, using the user's own story would be flagged as fabrication.
    """
    s = settings.normalized()
    return " ".join(filter(None, [s.stories, s.system_prompt]))
