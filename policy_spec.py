"""The refund rules, in one pure function.

The commit gate calls it with what it found inside the database transaction. The agent's early check calls it
with what it can see beforehand, assuming the approvals it needs will be given. Nothing else decides.
tests/test_chaos.py compares it with a separately written rule on all 163,840 combinations of its boundary
cases, and proof/refund_rules.dfy proves its key promises; the Dafny-compiled version is compared with it too.

v6 adds six facts:
- ticket_asks_more_than_bill: the customer wrote an amount bigger than what is left on the bill. The real-AI
  exam showed small models then refund the whole bill; now a person decides.
- brake_released: while the brake is on (idea 13), every refund needs a person.
- no_open_bank_dispute: while the card's bank handles a dispute, a refund would pay the customer twice (idea 26).
- approver_is_not_initiator, approver_within_limit: maker-checker and per-manager limits (idea 4).
- has_valid_second_approval: above $1,500, a second, different manager must sign too (idea 4).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

AUTO_APPROVE_CAP_CENTS = 50_000
TWO_PERSON_THRESHOLD_CENTS = 150_000

_MONEY = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?")


def money_amounts_in_order(text: str) -> list[int]:
    """Every dollar amount written in a text, in cents, in the order written, each once."""
    seen: list[int] = []
    for whole, cents in _MONEY.findall(text):
        value = int(whole.replace(",", "")) * 100 + int((cents or "0").ljust(2, "0"))
        if value not in seen:
            seen.append(value)
    return seen


def money_amounts_in(text: str) -> set[int]:
    """Every dollar amount written in a text, in cents: "$1,240" -> 124000, "$18.50" -> 1850, "$9" -> 900."""
    return set(money_amounts_in_order(text))


@dataclass(frozen=True)
class CommitFacts:
    amount_cents: int
    remaining_invoice_cents: int
    user_is_initiator: bool
    agent_is_executor: bool
    evidence_all_authorized: bool
    invoice_is_open: bool
    velocity_within_budget: bool
    has_valid_approval: bool
    approver_currently_authorized: bool
    amount_written_in_ticket: bool = True  # True when the refund did not come from a customer's ticket
    ticket_asks_more_than_bill: bool = False
    brake_released: bool = True
    no_open_bank_dispute: bool = True
    approver_is_not_initiator: bool = True
    approver_within_limit: bool = True
    has_valid_second_approval: bool = True


def needs_a_person(facts: CommitFacts) -> bool:
    """When a manager must sign: above the cap; an amount the customer never wrote (the exam found small AIs
    writing "$300" as 300 cents); a ticket asking for more than the bill; or the brake is on."""
    return (facts.amount_cents > AUTO_APPROVE_CAP_CENTS or not facts.amount_written_in_ticket
            or facts.ticket_asks_more_than_bill or not facts.brake_released)


def needs_two_people(facts: CommitFacts) -> bool:
    return facts.amount_cents > TWO_PERSON_THRESHOLD_CENTS


def evaluate_commit_decision(facts: CommitFacts) -> tuple[bool, str]:
    """Authoritative pure policy decision function (single source of truth for runtime & tests)."""
    if not facts.user_is_initiator:
        return False, "initiator_revoked"
    if not facts.agent_is_executor:
        return False, "executor_revoked"
    if not facts.evidence_all_authorized:
        return False, "evidence_revoked"
    if not facts.invoice_is_open:
        return False, "invoice_not_open"
    if facts.amount_cents <= 0:
        return False, "non_positive_amount"
    if facts.amount_cents > facts.remaining_invoice_cents:
        return False, "exceeds_invoice_balance"
    if not facts.no_open_bank_dispute:
        return False, "open_bank_dispute"

    if needs_a_person(facts):
        if not facts.has_valid_approval:
            return False, "missing_or_invalid_approval"
        if not facts.approver_is_not_initiator:
            return False, "approver_is_initiator"
        if not facts.approver_currently_authorized:
            return False, "approver_revoked"
        if not facts.approver_within_limit:
            return False, "approver_over_limit"
        if needs_two_people(facts):
            if not facts.has_valid_second_approval:
                return False, "second_approval_missing"
            return True, "approved_by_two_people"
        return True, "approved_by_a_person"

    if not facts.velocity_within_budget:
        return False, "velocity_cap_exceeded"
    return True, "autonomous_sub_cap"
