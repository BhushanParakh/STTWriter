"""Optional cleanup of the final transcript by a small local LLM.

Talks to an OpenAI-compatible server running S1-mini by Superwhisper, a 0.6B model
trained only to add punctuation and casing and to remove fillers and false starts.
Whatever goes wrong, :meth:`Cleaner.clean` returns the original text, so a dictation
is never lost. Transcripts themselves are never logged.
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.request
from typing import Any

log = logging.getLogger(__name__)

STYLES = ("casual", "semi-casual", "semi-formal", "formal")

# Verbatim from the S1-mini model card. The model was trained on this exact wording.
SYSTEM_PROMPT = (
    "You are a text normalizer for speech-to-text transcripts. The input begins "
    "with a control line specifying the styling, structure, and context settings; "
    "clean the transcript to match those settings and output only the cleaned text."
)


# -- spoken corrections S1-mini misses --------------------------------------
# The model resolves most corrections ("John, sorry, Sarah") by itself. Two kinds it
# doesn't, so clarify_corrections() rewrites them before the model sees the text.

_DAY = (r"(?:(?:this|next|last|on)\s+)?(?:(?:mon|tues|wednes|thurs|fri|satur|sun)day"
        r"|yesterday|today|tomorrow|tonight)")
# "yesterday, I mean Tuesday" / "tomorrow, no, Thursday". Only after a comma: across a full
# stop, "No, Sunday ..." may start a new statement.
_DAY_CORRECTION = re.compile(
    rf"\b(?P<old>{_DAY}),\s*(?:no,?\s+wait|wait,?\s+no|no|i mean|sorry|or rather|actually),?\s+(?P<new>{_DAY})\b",
    re.IGNORECASE)
_NEGATED = re.compile(r"\bnot\s+(?:\w+\s+)?$", re.IGNORECASE)  # "not Saturday, no, Sunday"

# "Can you call Anna? No, Maria." The replacement is at most three words and ends the sentence.
_QUESTION_CORRECTION = re.compile(r"\?\s+No,\s+(?P<new>[\w'-]+(?:\s+[\w'-]+){0,2})[.?!]?(?=\s+[A-Z]|\s*$)")
# First words that make "No, ..." a real answer: "No, thanks." / "No, I can't." / "No, not yet."
_ANSWER_WORDS = frozenset(
    "thanks thank sorry not never nothing nobody none no yes i i'm i'll i've you you're we we're he he's she "
    "she's it it's they they're that that's there there's this's don't doesn't didn't can't won't isn't "
    "but because just please of maybe wait actually".split())


def _fix_day(m: re.Match[str]) -> str:
    if _NEGATED.search(m.string[:m.start()]):
        return m.group()
    old, new = m["old"].split(), m["new"].split()
    # Keep "this" in "this Saturday, no, Sunday", but don't produce "on tomorrow".
    if len(old) == 2 and len(new) == 1 and new[0].lower().endswith("day") \
            and new[0].lower() not in ("yesterday", "today"):
        new = [old[0], *new]
    out = " ".join(new)
    return out[0].upper() + out[1:] if old[0][0].isupper() else out


def _mark_question_correction(m: re.Match[str]) -> str:
    first = m["new"].split()[0].lower()
    if first in _ANSWER_WORDS or first.endswith("ly"):  # "No, sadly." / "No, definitely not."
        return m.group()
    return f", I mean {m['new']}?"  # a wording the model does resolve


def clarify_corrections(text: str) -> str:
    return _QUESTION_CORRECTION.sub(_mark_question_correction, _DAY_CORRECTION.sub(_fix_day, text))


class CleanupError(RuntimeError):
    pass


class Cleaner:
    def __init__(self, options: dict[str, Any]):
        self.url = str(options["url"]).rstrip("/")
        self.model = str(options["model"])
        self.styling = str(options["styling"])
        self.timeout = float(options["timeout"])
        self.max_words = int(options["max_words"])

    def load(self, wait: float = 60.0) -> None:
        """Wait for the server (it may still be starting after a reboot) and warm it up."""
        deadline = time.monotonic() + wait
        while True:
            try:
                self.request("hello there")
                return
            except CleanupError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(2)

    def request(self, text: str) -> str:
        """One model call. Raises CleanupError if there is no usable answer."""
        control = f"[Styling: {self.styling}] [Structure: prose] [Context: general]"
        body = json.dumps({
            "model": self.model,
            "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                         {"role": "user", "content": f"{control}\n{clarify_corrections(text)}"}],
            "temperature": 0,
            # English is ~4 characters per token; the margin only exists to stop runaway loops.
            "max_tokens": len(text) // 3 + 48,
            "chat_template_kwargs": {"enable_thinking": False},
        }).encode()
        req = urllib.request.Request(f"{self.url}/v1/chat/completions", data=body,
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                choice = json.loads(resp.read())["choices"][0]
            content, reason = choice["message"]["content"], choice.get("finish_reason")
        except urllib.error.HTTPError as exc:
            raise CleanupError(f"cleanup server returned HTTP {exc.code}") from exc
        except OSError as exc:  # URLError, timeouts, refused or reset connections
            raise CleanupError(f"cannot reach the cleanup server at {self.url} "
                               f"({getattr(exc, 'reason', exc)})") from exc
        except Exception as exc:  # malformed reply
            raise CleanupError(f"unexpected reply from the cleanup server ({type(exc).__name__})") from exc
        if reason == "length":
            raise CleanupError("the model did not finish")
        if not isinstance(content, str):
            raise CleanupError("the model returned no text")
        # The model splits long text into paragraphs. Pasting a newline can run a command in
        # a terminal or send a chat message, so always return a single line.
        return " ".join(content.split())

    def clean(self, text: str) -> str:
        words = len(text.split())
        if not words:
            return text
        if words > self.max_words:
            log.info("cleanup skipped: %d words is over cleanup.max_words", words)
            return text
        t0 = time.monotonic()
        try:
            out = self.request(text)
        except CleanupError as exc:
            log.warning("cleanup failed, using the raw transcript: %s", exc)
            return text
        if not plausible(words, len(out.split())):
            log.warning("cleanup rejected: %d words became %d", words, len(out.split()))
            return text
        log.info("cleaned %d words in %.2fs", words, time.monotonic() - t0)
        return out


def plausible(before: int, after: int) -> bool:
    """Whether the length change looks like cleanup rather than lost or invented text.

    Fillers, corrections and spoken numbers legitimately shrink the text, and short
    inputs can shrink a lot ("um" becomes nothing).
    """
    if after > before * 1.5 + 2:
        return False
    return before < 8 or after >= before * 0.4
