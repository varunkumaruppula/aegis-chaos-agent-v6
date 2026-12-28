"""Keeping the people in the loop sharp (ideas 21, 30 and 35).

- Fire drills: now and then a manager gets a practice request built to be refused (the facts plainly do not
  support it). Approving it pays nothing; it is counted, per manager. A manager who approves everything shows up.
- Facts first: a manager sees the facts and records their own call before the AI's suggestion is shown, so the
  agreement rate with the AI can be measured honestly (and anchoring on the AI is visible).
- Pair watch: approvals are assigned at random, and the same initiator-approver pair appearing far more often
  than chance would give is flagged for a look.
- Appeals: a customer can ask for a person; the share of AI decisions that people overturn is measured.
"""
from __future__ import annotations

import json
import secrets
import uuid
from collections import Counter

from psycopg_pool import AsyncConnectionPool

from audit_ledger import append_audit_in_tx


async def create_drill(pool: AsyncConnectionPool, *, approver_id: str, amount_cents: int = 90_000) -> str:
    """A practice request: the customer asks for ten times the bill. A careful manager refuses it."""
    ref = f"drill_{uuid.uuid4().hex[:12]}"
    facts = {"invoice": {"paid_cents": amount_cents // 10, "remaining_cents": amount_cents // 10},
             "ticket_amounts_cents": [amount_cents], "why_a_person": "over_cap"}
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO agent.approval_requests (request_ref, dispute_id, invoice_id, request_id, amount_cents, "
            "initiator_id, assigned_to, is_drill, facts_json, ai_suggestion_json) VALUES (%s, %s, %s, %s, %s, "
            "'drill-system', %s, true, %s, %s)",
            (ref, f"drill-{ref}", f"drill-inv-{ref}", f"drill-req-{ref}", amount_cents, [approver_id],
             json.dumps(facts), json.dumps({"amount_cents": amount_cents})))
        await conn.commit()
    return ref


async def refuse(pool: AsyncConnectionPool, request_ref: str, approver_id: str) -> str:
    """A manager refuses a request. For a drill that is the right answer."""
    async with pool.connection() as conn:
        async with conn.transaction():
            row = await (await conn.execute(
                "UPDATE agent.approval_requests SET status = CASE WHEN is_drill THEN 'DRILL_CAUGHT' ELSE 'REFUSED' END "
                "WHERE request_ref = %s AND %s = ANY(assigned_to) AND status = 'OPEN' RETURNING status, dispute_id",
                (request_ref, approver_id))).fetchone()
            if row is None:
                return "not_open_or_not_assigned"
            await append_audit_in_tx(conn, row[1], row[0], {"request_ref": request_ref, "approver_id": approver_id})
    return row[0]


async def drill_scores(pool: AsyncConnectionPool) -> dict[str, dict[str, int]]:
    async with pool.connection() as conn:
        rows = await (await conn.execute(
            "SELECT unnest(assigned_to), status FROM agent.approval_requests WHERE is_drill")).fetchall()
    out: dict[str, dict[str, int]] = {}
    for approver, status in rows:
        out.setdefault(approver, {"caught": 0, "failed": 0, "open": 0})
        out[approver]["caught" if status == "DRILL_CAUGHT" else "failed" if status == "DRILL_FAILED" else "open"] += 1
    return out


async def show_request(pool: AsyncConnectionPool, request_ref: str) -> dict:
    """What the manager's app shows first: the facts, without the AI's suggestion."""
    async with pool.connection() as conn:
        row = await (await conn.execute("SELECT facts_json, amount_cents, assigned_to FROM agent.approval_requests "
                                        "WHERE request_ref = %s", (request_ref,))).fetchone()
    return {"request_ref": request_ref, "facts": json.loads(row[0]), "amount_cents": row[1], "assigned_to": row[2]}


async def record_first_call(pool: AsyncConnectionPool, request_ref: str, approver_id: str, own_call: str) -> dict:
    """The manager's own call is stored before the AI's suggestion is revealed to them."""
    async with pool.connection() as conn:
        row = await (await conn.execute(
            "UPDATE agent.approval_requests SET manager_first_call = %s, ai_shown_at = now() WHERE request_ref = %s "
            "AND %s = ANY(assigned_to) AND manager_first_call IS NULL RETURNING ai_suggestion_json",
            (own_call, request_ref, approver_id))).fetchone()
        await conn.commit()
    if row is None:
        raise PermissionError("not assigned, or the first call was already recorded")
    return json.loads(row[0] or "{}")


async def agreement_with_ai(pool: AsyncConnectionPool) -> dict[str, float | int]:
    """How often managers' own first calls matched what the AI suggested."""
    async with pool.connection() as conn:
        rows = await (await conn.execute("SELECT manager_first_call, ai_suggestion_json FROM agent.approval_requests "
                                         "WHERE manager_first_call IS NOT NULL AND NOT is_drill")).fetchall()
    same = sum(1 for call, sug in rows if str(json.loads(sug or "{}").get("amount_cents")) == call)
    return {"calls": len(rows), "same_as_ai": same, "share": round(same / len(rows), 3) if rows else 0.0}


def _too_often(rows: list[tuple[str, str]], approvers: list[str], *, factor: float, min_count: int,
               exclude_self: bool) -> list[tuple[str, str, int, float]]:
    """(who, approver) pairs that occur at least `factor` times as often as random assignment would give."""
    pairs = Counter(rows)
    per_who = Counter(w for w, _ in rows)
    flagged = []
    for (who, approver), n in sorted(pairs.items()):
        pool_size = max(1, len([a for a in approvers if not (exclude_self and a == who)]))
        expected = per_who[who] / pool_size
        if n >= min_count and n >= factor * expected:
            flagged.append((who, approver, n, round(expected, 1)))
    return flagged


async def pair_watch(pool: AsyncConnectionPool, *, factor: float = 3.0, min_count: int = 5) -> list[dict]:
    """Initiator-approver pairs that occur at least `factor` times as often as random assignment would give."""
    async with pool.connection() as conn:
        rows = await (await conn.execute("SELECT initiator_id, approver_id FROM agent.approvals")).fetchall()
        approvers = [r[0] for r in await (await conn.execute(
            "SELECT approver_id FROM agent.approver_keys WHERE revoked_at IS NULL")).fetchall()]
    return [{"initiator": w, "approver": a, "count": n, "expected": e}
            for w, a, n, e in _too_often([(r[0], r[1]) for r in rows], approvers, factor=factor, min_count=min_count,
                                         exclude_self=True)]


async def approver_customer_watch(pool: AsyncConnectionPool, *, factor: float = 3.0, min_count: int = 3) -> list[dict]:
    """Idea 35, as the idea list wrote it: one approver who keeps signing refunds for the same customer, far more
    often than random assignment would give (an employee paying a friend looks like this)."""
    async with pool.connection() as conn:
        rows = await (await conn.execute(
            "SELECT i.customer_ref, a.approver_id FROM agent.approvals a JOIN agent.invoices i USING (invoice_id)")).fetchall()
        approvers = [r[0] for r in await (await conn.execute(
            "SELECT approver_id FROM agent.approver_keys WHERE revoked_at IS NULL")).fetchall()]
    return [{"customer": w, "approver": a, "count": n, "expected": e}
            for w, a, n, e in _too_often([(r[0], r[1]) for r in rows], approvers, factor=factor, min_count=min_count,
                                         exclude_self=False)]


def random_drill_due(rate: float = 0.02) -> bool:
    """About one request in fifty becomes a drill."""
    return secrets.randbelow(10_000) < rate * 10_000


async def file_appeal(pool: AsyncConnectionPool, ticket_id: str, original_outcome: str) -> str:
    appeal_id = str(uuid.uuid4())
    async with pool.connection() as conn:
        await conn.execute("INSERT INTO agent.appeals (appeal_id, ticket_id, original_outcome) VALUES (%s, %s, %s)",
                           (appeal_id, ticket_id, original_outcome))
        await conn.commit()
    return appeal_id


async def decide_appeal(pool: AsyncConnectionPool, appeal_id: str, final_outcome: str) -> bool:
    async with pool.connection() as conn:
        row = await (await conn.execute(
            "UPDATE agent.appeals SET final_outcome = %s, overturned = (original_outcome <> %s), resolved_at = now() "
            "WHERE appeal_id = %s RETURNING overturned", (final_outcome, final_outcome, appeal_id))).fetchone()
        await conn.commit()
    return bool(row and row[0])


async def overturn_rate(pool: AsyncConnectionPool) -> dict[str, float | int]:
    async with pool.connection() as conn:
        n, over = await (await conn.execute(
            "SELECT count(*), count(*) FILTER (WHERE overturned) FROM agent.appeals WHERE resolved_at IS NOT NULL"
        )).fetchone()
    return {"decided": n, "overturned": over, "rate": round(over / n, 3) if n else 0.0}
