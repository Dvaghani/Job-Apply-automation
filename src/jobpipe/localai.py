"""A small model on this machine that picks drop-down options on a form.

Rules handle the fields they recognise. A drop-down they don't ("Highest
degree", "Deutschkenntnisse", "How did you hear about us?") goes to a local
model through Ollama: free per use, and your profile never leaves the
machine. It only ever picks one of the options it is shown, or nothing;
what only you can answer (salary, dates, personal or legal details) is
never asked of it.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

DEFAULT_URL = "http://127.0.0.1:11434"
# The first call loads the model; from an external drive that took a minute.
TIMEOUT_SECONDS = 240
# Kept loaded between fields and jobs, and let go of a while after the last.
KEEP_ALIVE = "30m"
MAX_OPTIONS = 60

SYSTEM = (
    "You fill in one drop-down field of a job application form for the candidate. "
    "Choose the option that is true for the candidate according to the profile. "
    "Copy the option's text exactly. If the profile does not say, or no option "
    "fits, choose nothing. Never guess. "
    'Reply only with JSON: {"option": "<exact option text, or empty>"}'
)


class LocalAIError(RuntimeError):
    """The local model could not be reached or answered nonsense."""


@dataclass
class Picker:
    model: str
    url: str = DEFAULT_URL
    timeout: float = TIMEOUT_SECONDS

    def pick(self, question: str, options: list[str], profile: str) -> str | None:
        """One of `options` for `question`, or None when the profile doesn't say."""
        offered = [o.strip() for o in options if o and o.strip()][:MAX_OPTIONS]
        if not question.strip() or not offered:
            return None
        prompt = (f"Profile:\n{profile.strip()}\n\nField: {question.strip()}\n"
                  "Options: " + " | ".join(offered))
        reply = self._chat(prompt)
        try:
            chosen = str(json.loads(reply).get("option") or "").strip()
        except (ValueError, AttributeError) as exc:
            raise LocalAIError(f"the local model did not answer in JSON: {reply[:80]!r}") from exc
        # Only an option that is really there: a made-up value is no answer.
        for option in offered:
            if chosen.lower() == option.lower():
                return option
        return None

    def _chat(self, prompt: str) -> str:
        body = json.dumps({
            "model": self.model, "stream": False, "format": "json",
            "keep_alive": KEEP_ALIVE, "options": {"temperature": 0},
            "messages": [{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": prompt}],
        }).encode()
        request = urllib.request.Request(
            self.url.rstrip("/") + "/api/chat", data=body,
            headers={"Content-Type": "application/json"})
        started = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                data = json.load(response)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise LocalAIError(f"local model {self.model} at {self.url}: {exc}") from exc
        log.info("local model answered in %.1fs", time.monotonic() - started)
        message = data.get("message") if isinstance(data, dict) else None
        if not isinstance(message, dict):
            raise LocalAIError(f"local model {self.model}: unexpected reply")
        return str(message.get("content") or "")


def from_settings(model: str, url: str = "") -> Picker | None:
    """A picker, or None when no local model is set."""
    model = (model or "").strip()
    if not model:
        return None
    url = (url or "").strip() or DEFAULT_URL
    if urlsplit(url).scheme not in ("http", "https"):
        raise LocalAIError(f"not a web address for the local model: {url}")
    return Picker(model=model, url=url)


def profile_text(applicant, resume_text: str, limit: int = 3000) -> str:
    """What the model knows about you: your saved details and answers, and the resume.

    Self-identification and credentials are left out.
    """
    from .fieldmap import CREDENTIAL, EEO

    lines = []
    for key, value in (applicant.fields or {}).items():
        if key in EEO or key in CREDENTIAL or value in (None, ""):
            continue
        lines.append(f"{key.replace('_', ' ')}: {value}")
    for question, answer in (applicant.answers or {}).items():
        lines.append(f"{question}: {answer}")
    lines.append(resume_text or "")
    return "\n".join(lines)[:limit]
