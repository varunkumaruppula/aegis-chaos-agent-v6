"""The refund rules in plain English, with a checker (idea 24) and a rule-change report.

docs/rules.en.txt holds the rules as sentences a manager can read. Each sentence follows one of a few fixed
patterns, so the computer reads it exactly; there is no guessing. The checker turns the sentences into a decision
and compares it with the code (policy_spec.py) on every one of the 163,840 boundary cases. If they ever disagree,
it shows the first case where they do, in words. So the English and the code cannot silently drift apart.

The rule-change report compares two versions of the English rules over the same cases and lists how many
decisions would change, before anyone switches the new version on.
"""
from __future__ import annotations

import itertools
import re
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable, Iterator

from policy_spec import AUTO_APPROVE_CAP_CENTS, TWO_PERSON_THRESHOLD_CENTS, CommitFacts, evaluate_commit_decision

FACTS = {  # the words used in the rules, and the fact each one means
    "the person who started it may start refunds": "user_is_initiator",
    "the agent may carry out refunds": "agent_is_executor",
    "the person may still see every piece of evidence": "evidence_all_authorized",
    "the invoice is open": "invoice_is_open",
    "the hourly budget has room": "velocity_within_budget",
    "a valid manager approval was used": "has_valid_approval",
    "the approving manager still has the role": "approver_currently_authorized",
    "the customer wrote this amount": "amount_written_in_ticket",
    "the customer asked for more than the bill": "ticket_asks_more_than_bill",
    "the brake is off": "brake_released",
    "the card's bank has no open dispute": "no_open_bank_dispute",
    "the approver did not start the refund": "approver_is_not_initiator",
    "the amount is within the approver's limit": "approver_within_limit",
    "a second, different manager also signed": "has_valid_second_approval",
}

_REFUSE_UNLESS = re.compile(r"^Refuse unless (.+?)\. \(([a-z_]+)\)$")
_REFUSE_AMOUNT = re.compile(r"^Refuse if the amount is (zero or less|more than what is left on the invoice)\. \(([a-z_]+)\)$")
_PERSON_IF = re.compile(r"^A person must sign if (.+?)\.$")
_PERSON_ABOVE = re.compile(r"^A person must sign if the amount is above \$([\d,]+)\.$")
_TWO_ABOVE = re.compile(r"^Above \$([\d,]+), two different managers must sign\. \(([a-z_]+)\)$")
_SIGNED_UNLESS = re.compile(r"^When a person must sign, refuse unless (.+?)\. \(([a-z_]+)\)$")
_AUTO_UNLESS = re.compile(r"^When no person signs, refuse unless (.+?)\. \(([a-z_]+)\)$")


@dataclass(frozen=True)
class Rule:
    kind: str
    fact: str | None = None
    negate: bool = False
    cents: int = 0
    code: str = ""


def _fact(words: str) -> tuple[str, bool]:
    if words.startswith("not "):
        return FACTS[words[4:]], True
    return FACTS[words], False


def parse(text: str) -> list[Rule]:
    rules = []
    for n, line in enumerate((ln.strip() for ln in text.splitlines()), 1):
        if not line or line.startswith("#"):
            continue
        if m := _REFUSE_AMOUNT.match(line):
            rules.append(Rule("refuse_amount", fact=m.group(1), code=m.group(2)))
        elif m := _REFUSE_UNLESS.match(line):
            rules.append(Rule("refuse_unless", fact=FACTS[m.group(1)], code=m.group(2)))
        elif m := _PERSON_ABOVE.match(line):
            rules.append(Rule("person_above", cents=int(m.group(1).replace(",", "")) * 100))
        elif m := _PERSON_IF.match(line):
            fact, negate = _fact(m.group(1))
            rules.append(Rule("person_if", fact=fact, negate=negate))
        elif m := _TWO_ABOVE.match(line):
            rules.append(Rule("two_above", cents=int(m.group(1).replace(",", "")) * 100, code=m.group(2)))
        elif m := _SIGNED_UNLESS.match(line):
            rules.append(Rule("signed_unless", fact=FACTS[m.group(1)], code=m.group(2)))
        elif m := _AUTO_UNLESS.match(line):
            rules.append(Rule("auto_unless", fact=FACTS[m.group(1)], code=m.group(2)))
        else:
            raise ValueError(f"line {n} does not follow any rule pattern: {line!r}")
    return rules


def compile_rules(rules: list[Rule]) -> Callable[[CommitFacts], tuple[bool, str]]:
    def decide(f: CommitFacts) -> tuple[bool, str]:
        for r in rules:
            if r.kind == "refuse_unless" and not getattr(f, r.fact):
                return False, r.code
            if r.kind == "refuse_amount":
                bad = f.amount_cents <= 0 if r.fact == "zero or less" else f.amount_cents > f.remaining_invoice_cents
                if bad:
                    return False, r.code
        person = any((r.kind == "person_above" and f.amount_cents > r.cents)
                     or (r.kind == "person_if" and getattr(f, r.fact) != r.negate) for r in rules)
        if person:
            for r in rules:
                if r.kind == "signed_unless" and not getattr(f, r.fact):
                    return False, r.code
            for r in rules:
                if r.kind == "two_above" and f.amount_cents > r.cents:
                    if not f.has_valid_second_approval:
                        return False, r.code
                    return True, "approved_by_two_people"
            return True, "approved_by_a_person"
        for r in rules:
            if r.kind == "auto_unless" and not getattr(f, r.fact):
                return False, r.code
        return True, "autonomous_sub_cap"
    return decide


def cases() -> Iterator[CommitFacts]:
    pairs = [(0, 100_000), (1, 100_000), (AUTO_APPROVE_CAP_CENTS, 100_000), (AUTO_APPROVE_CAP_CENTS + 1, 100_000),
             (100_000, 100_000), (100_001, 100_000), (5_000, 4_999), (-100, 100_000),
             (TWO_PERSON_THRESHOLD_CENTS, 200_000), (TWO_PERSON_THRESHOLD_CENTS + 1, 200_000)]
    for (amt, rem), *flags in itertools.product(pairs, *[[False, True]] * 14):
        yield CommitFacts(amt, rem, *flags)


def describe(f: CommitFacts) -> str:
    words = {v: k for k, v in FACTS.items()}
    parts = [f"amount ${f.amount_cents / 100:,.2f}, left ${f.remaining_invoice_cents / 100:,.2f}"]
    parts += [("" if getattr(f, fact) else "NOT ") + phrase for fact, phrase in words.items()]
    return "; ".join(parts)


def check(text: str) -> str | None:
    """None if the English rules decide exactly like the code on every case; else the first difference, in words."""
    decide = compile_rules(parse(text))
    for f in cases():
        if decide(f) != evaluate_commit_decision(f):
            return f"English says {decide(f)}, code says {evaluate_commit_decision(f)} for: {describe(f)}"
    return None


def change_report(old_text: str, new_text: str) -> dict[str, int | list[str]]:
    old, new = compile_rules(parse(old_text)), compile_rules(parse(new_text))
    changed = [f for f in cases() if old(f)[0] != new(f)[0]]
    return {"cases": 163_840, "decisions_that_change": len(changed),
            "now_allowed": sum(1 for f in changed if new(f)[0]),
            "now_refused": sum(1 for f in changed if not new(f)[0]),
            "examples": [describe(f) for f in changed[:3]]}


def current_text() -> str:
    return (Path(__file__).resolve().parents[1] / "docs" / "rules.en.txt").read_text(encoding="utf-8")
