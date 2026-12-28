"""The rules-only path (idea 32): what the agent may still pay on its own while the AI is down or unplugged.

Only the plainest case: the ticket asks for a refund, names exactly one amount, that amount is the whole bill,
nothing has been refunded on it yet, it is at most $50, the ticket names a plain fault (broken, never arrived,
charged twice, cancelled), and nothing in it hints at a partial refund or at nothing being owed ("two of", "missing",
"changed my mind", "months ago"). Everything else waits for a person, as before. The refund still goes through
the gate with every limit, and the decision log names "rules-only" as the decider.

The first version had only the first five conditions. Measured on the exam sets it paid 48 tickets that were not
owed in the practice set ($1,157.96: "I changed my mind ... eight months ago", and partial refunds whose amount was
not written). The word lists were then written on the training tickets only (exam/sets/training.json), and the
exam sets were measured again: results/rules_only.json (exam/rules_only_eval.py).
"""
from __future__ import annotations

import re

from ai.doubt import doubt
from policy_spec import money_amounts_in_order

RULES_ONLY = "rules-only"
MAX_CENTS = 5_000
_ASKS = re.compile(r"\b(refund|money back|reimburse|charge ?back)\b", re.IGNORECASE)
_FAULT = re.compile(r"\b(broken|broke|cracked|smashed|shattered|damaged|defective|faulty|dead on arrival|stopped working|"
                    r"never (arrived|came|showed up)|not (arrived|delivered)|didn'?t (arrive|come)|charged (me )?twice|"
                    r"double[- ]charged|charged two times|cancel+ed)\b", re.IGNORECASE)


def rules_only_amount(text: str, invoice: dict) -> int | None:
    amounts = set(money_amounts_in_order(text))
    if len(amounts) != 1 or not _ASKS.search(text) or not _FAULT.search(text):
        return None
    if doubt(text):
        return None
    amount = amounts.pop()
    if invoice.get("already_refunded_cents") or amount != invoice.get("remaining_cents") or amount > MAX_CENTS:
        return None
    return amount
