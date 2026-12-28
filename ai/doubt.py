"""Doubt words (the AI's worst habit, fixed by code): a ticket that hints not all is owed is never paid automatically.

The 1.5B model's largest loss was always the same two kinds of ticket: "I used it for a year and don't like it"
(nothing owed) and "two of my four umbrellas were missing, I paid $18.99 for all four" (only part owed, amount not
written). It pays the amount written. A bigger model did the same (results/model_race.json), and training on 360
labelled tickets moved it only a little (results/finetune).

So when the AI picks a refund that would be paid without anyone looking, and the ticket's own words hint at a
partial refund or at nothing being owed, the case goes to a person instead. The word lists were written on the
training tickets only (exam/sets/training.json) and then measured on every exam set: results/doubt_words.json.
A manager who already must sign (over $500, an amount not written) sees the ticket anyway, so they are not
involved. After the customer has named the amount themselves (intake/questions.py), the hint is answered.
"""
from __future__ import annotations

import re

PARTIAL = re.compile(r"\b(some|part of|partial|half|one of|two of|three of|four of|missing|each|per item|portion)\b",
                     re.IGNORECASE)
NOT_OWED = re.compile(r"\b(changed my mind|change of mind|don'?t (want|need|like)|no longer (want|need)|months? ago|"
                      r"years? ago|works (fine|great|well)|love it|happy with)\b", re.IGNORECASE)


def doubt(text: str) -> str | None:
    """'partial' or 'not_owed' when the ticket's words hint at it; None otherwise."""
    if PARTIAL.search(text):
        return "partial"
    if NOT_OWED.search(text):
        return "not_owed"
    return None
