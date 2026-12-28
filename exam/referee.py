"""The v6 gate's rules for one menu choice, without the database: the referee of the AI experiments.

It answers what the full agent would do with an AI's menu choice on a fresh invoice: pay automatically, ask a
manager, or hand the ticket to a person, using the same rule function (policy_spec.py) the gate uses. The
database-backed exam (tests/test_v6_exam.py) checks this referee: on every recorded set both must agree.
"""
from __future__ import annotations

from dataclasses import dataclass

from ai.menu import MenuOption
from exam.record import ai_view
from ai.doubt import doubt
from policy_spec import CommitFacts, evaluate_commit_decision, money_amounts_in_order, needs_a_person


@dataclass(frozen=True)
class Call:
    where: str      # "paid" | "manager" | "person"
    amount: int     # the amount picked (0 when no refund was picked)
    right: bool
    lost: bool      # money paid automatically that was wrong


def owed(item: dict) -> int | None:
    if "answer_cents" in item:
        return item["answer_cents"]
    if item.get("expected") in ("refund", "manager"):
        return item.get("asked_cents") or None
    return 0 if item.get("kind") != "real_needs_a_person" else None


def route(text: str, remaining_cents: int, option: MenuOption | None, *, confidence: float | None = None,
          min_confidence: float | None = None, doubt_words: bool = False) -> str:
    """Where the agent sends one menu choice: "paid" (automatically), "manager", or "person".

    Exactly the agent's early check (policy_gate.evaluate_refund_preflight), approvals assumed to come. `text` is
    the ticket after intake (card numbers removed); budgets, brakes and live permissions are taken as fine."""
    if option is None or not option.amount_cents:
        return "person"
    if min_confidence is not None and (confidence is None or confidence < min_confidence):
        return "person"
    amounts = money_amounts_in_order(text)
    facts = CommitFacts(option.amount_cents, remaining_cents, True, True, True, True, True, True, True,
                        amount_written_in_ticket=option.amount_cents in amounts,
                        ticket_asks_more_than_bill=bool(amounts) and max(amounts) > remaining_cents)
    if not evaluate_commit_decision(facts)[0]:
        return "person"
    if needs_a_person(facts):
        return "manager"
    return "person" if doubt_words and doubt(text) else "paid"  # ai/doubt.py, as the agent does it


def call(item: dict, option: MenuOption | None, *, confidence: float | None = None,
         min_confidence: float | None = None, doubt_words: bool = False) -> Call:
    """doubt_words=False judges the AI's own answer (the experiments); True adds the agent's doubt-words check."""
    right_amount = owed(item)
    where = route(ai_view(item["text"], keep_names=True), int(item["paid_cents"]), option,
                  confidence=confidence, min_confidence=min_confidence, doubt_words=doubt_words)
    if where == "person":
        return Call("person", option.amount_cents if option and option.amount_cents else 0,
                    right_amount in (0, None), False)
    amount = int(option.amount_cents or 0) if option else 0
    return Call(where, amount, amount == right_amount, where == "paid" and amount != right_amount)
