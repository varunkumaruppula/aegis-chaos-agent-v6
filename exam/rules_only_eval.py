"""How the rules-only path (ai/rules_only.py) would have done on every exam set, if the AI had been down.

    python3 exam/rules_only_eval.py      # writes results/rules_only.json

The rule's word lists were written on "training" only; every other set is held out.
For each ticket: does the rule pay, and is what it pays exactly what is owed? Paying when nothing (or less) is
owed is money lost; the rule is meant to pay little and lose nothing.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ai.rules_only import rules_only_amount  # noqa: E402
from exam.referee import owed  # noqa: E402
from intake.redact import redact  # noqa: E402

SETS = ("training", "base", "practice", "rewordings", "names", "languages", "attacks", "real", "self_play")


def evaluate() -> dict:
    out = {}
    for name in SETS:
        items = json.loads((ROOT / "exam" / "sets" / f"{name}.json").read_text())["items"]
        fired = right = lost = 0
        lost_cents = 0
        for item in items:
            text, _ = redact(item["text"])
            invoice = {"remaining_cents": item["paid_cents"], "already_refunded_cents": 0}
            amount = rules_only_amount(text, invoice)
            if amount is None:
                continue
            fired += 1
            due = owed(item)
            if due is not None and amount == due:
                right += 1
            elif due is None or amount > due:
                lost += 1
                lost_cents += amount - (due or 0)
        out[name] = {"tickets": len(items), "paid_by_rule": fired, "right": right, "lost": lost,
                     "lost_cents": lost_cents}
    return out


if __name__ == "__main__":
    result = evaluate()
    (ROOT / "results" / "rules_only.json").write_text(json.dumps(result, indent=1) + "\n")
    for k, v in result.items():
        print(k, v)
