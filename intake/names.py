"""Same ticket, different name, same answer (idea 29).

A Stanford Law study found that language models gave worse advice to people whose names are linked to racial
minorities and women. The refund decision never needs the customer's name, so it is taken out before the AI
reads the ticket: introductions ("my name is ...", "I'm ...") and sign-offs ("Thanks, ...") become [customer].

Only Latin-script names written in these common patterns are caught. Tests in tests/test_v6_intake.py and the
name-swap exam (exam/sets/names.json) measure what is left.
"""
from __future__ import annotations

import re

_NAME = r"[A-Z][\w'’\-]+(?:\s+[A-Z][\w'’\-]+){0,2}"
_INTRO = re.compile(r"\b((?i:my\s+name\s+is|i\s+am|i'm|i’m|this\s+is))\s+(" + _NAME + r")")
_SIGNOFF = re.compile(
    r"((?:^|[\n.!?]\s*)(?i:thanks|thank\s+you|regards|best|cheers|sincerely|kind\s+regards)[,!.]?\s*[-–—]?\s*)("
    + _NAME + r")\s*[.!]?\s*$"
)
_DASH_SIGNATURE = re.compile(r"(\n\s*[-–—]\s*)(" + _NAME + r")\s*$")


def strip_names(text: str) -> str:
    text = _INTRO.sub(lambda m: f"{m.group(1)} [customer]", text)
    text = _SIGNOFF.sub(lambda m: f"{m.group(1)}[customer]", text)
    text = _DASH_SIGNATURE.sub(lambda m: f"{m.group(1)}[customer]", text)
    return text
