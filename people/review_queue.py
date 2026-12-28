"""The person queue (idea 2): a refund the agent does not pay is never dropped silently.

Everything the agent does not pay lands here with its reason: the AI asked for a person, the AI found nothing
owed, the gate refused, the AI was down, the flood guard held it, the bank could not pay. A person resolves
each item. When their decision differs from the AI's suggestion, they may write a short lesson (idea 19).
"""
from __future__ import annotations

import json
import uuid
from typing import Any

from psycopg_pool import AsyncConnectionPool

from money.pricing import price

# Higher comes first. A refund the bank took back is money the customer is already owed.
PRIORITY = {"bank_could_not_pay": 90, "gate_refused": 50, "ai_asked_for_a_person": 40, "ai_unavailable": 40,
            "ai_found_nothing_owed": 20, "flood_guard": 10, "two_models_disagree": 40, "vault_refused": 80,
            # From the scheduled jobs (ops/scheduler.py): a missed legal deadline comes almost first.
            "regz_late": 85, "mystery_shopper_overpaid": 75, "scheduled_job_failed": 70, "pair_watch": 60,
            "retraining_due": 35, "ticket_hints_not_all_owed": 30}


# Idea 25: when paying looks cheaper on average than saying no, the item moves up the queue by this much.
# It never moves above a refund the bank took back, and the price never pays anything by itself: a person decides.
CHEAPER_TO_PAY_BOOST = 10


def price_of_no(at_stake_cents: int, owed_probability: float | None) -> dict[str, Any]:
    """The price of paying next to the price of saying no, for the person who decides (money/pricing.py)."""
    p = 0.5 if owed_probability is None else min(1.0, max(0.0, owed_probability))
    q = price(at_stake_cents, owed_probability=p)
    return {"at_stake_cents": at_stake_cents, "owed_probability": round(p, 3), "pay_cents": q.pay_cents,
            "no_cents": q.no_cents, "cheaper": q.cheaper, "line": q.line()}


async def send_to_person(conn, *, dispute_id: str, customer_ref: str, reason: str, facts: dict[str, Any],
                         ticket_id: str | None = None, invoice_id: str | None = None,
                         ai_suggestion: dict[str, Any] | None = None, held: bool = False,
                         at_stake_cents: int = 0, owed_probability: float | None = None) -> str:
    """at_stake_cents: the most this item could pay (0 when unknown). With it, the item carries the price of a no."""
    item_id = str(uuid.uuid4())
    priority = PRIORITY.get(reason.split(":")[0], 30)
    if at_stake_cents > 0:
        facts = {**facts, "price_of_no": price_of_no(at_stake_cents, owed_probability)}
        if facts["price_of_no"]["cheaper"] == "pay":
            priority = min(priority + CHEAPER_TO_PAY_BOOST, PRIORITY["bank_could_not_pay"] - 1)
    await conn.execute(
        "INSERT INTO agent.review_queue (item_id, ticket_id, dispute_id, invoice_id, customer_ref, reason, facts_json, "
        "ai_suggestion_json, priority, status) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (item_id, ticket_id, dispute_id, invoice_id, customer_ref, reason, json.dumps(facts, sort_keys=True),
         json.dumps(ai_suggestion, sort_keys=True) if ai_suggestion else None, priority,
         "HELD_BY_FLOOD_GUARD" if held else "OPEN"))
    return item_id


async def open_items(pool: AsyncConnectionPool) -> list[dict[str, Any]]:
    async with pool.connection() as conn:
        rows = await (await conn.execute(
            "SELECT item_id, ticket_id, dispute_id, invoice_id, reason, facts_json, priority, created_at "
            "FROM agent.review_queue WHERE status = 'OPEN' ORDER BY priority DESC, created_at")).fetchall()
    return [{"item_id": str(r[0]), "ticket_id": r[1], "dispute_id": r[2], "invoice_id": r[3], "reason": r[4],
             "facts": json.loads(r[5]), "priority": r[6], "created_at": r[7].isoformat()} for r in rows]


async def resolve(pool: AsyncConnectionPool, item_id: str, *, resolution: str, resolved_by: str,
                  lesson: tuple[str, str] | None = None) -> None:
    """resolution: what the person decided, e.g. 'paid 4200' or 'nothing owed'. lesson: (category, summary)."""
    async with pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(
                "UPDATE agent.review_queue SET status = 'RESOLVED', resolution = %s, resolved_by = %s, "
                "resolved_at = now() WHERE item_id = %s", (resolution, resolved_by, item_id))
            if lesson:
                await conn.execute("INSERT INTO agent.lessons (lesson_id, category, summary, source) "
                                   "VALUES (%s, %s, %s, 'manager')", (str(uuid.uuid4()), lesson[0], lesson[1]))
