"""The brake (idea 13): when the agent pays out unusually fast, every further refund needs a person.

It engages by itself once autonomous refunds of the last 15 minutes reach $900 (90% of the hourly budget), and a
manager can pull it by hand. Only a named person can release it, and both are written to the audit log.
The brake is the early, soft limit inside the app. The vault's limits are the hard ones, outside it: even an
attacker who controls the app and releases the brake cannot get past $1,500 an hour or $6,000 a day.
"""
from __future__ import annotations

from psycopg_pool import AsyncConnectionPool

from audit_ledger import append_audit_in_tx

WINDOW_MINUTES = 15
TRIPWIRE_CENTS = 90_000


async def brake_engaged(conn, agent_id: str) -> bool:
    row = await (await conn.execute(
        "SELECT 1 FROM agent.brakes WHERE scope IN ('global', %s) AND released_at IS NULL",
        (f"agent:{agent_id}",))).fetchone()
    return row is not None


async def recent_autonomous_spend(conn, agent_id: str) -> int:
    """Autonomous refunds in the window, counted from the last time a person released the brake."""
    row = await (await conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0) FROM agent.refund_outbox WHERE agent_id = %s "
        "AND approval_id IS NULL AND bulk_mandate_id IS NULL AND status NOT IN ('FAILED_TERMINAL', 'REVERSED') "
        "AND created_at > GREATEST(now() - make_interval(mins => %s), COALESCE((SELECT released_at FROM agent.brakes "
        "WHERE scope = %s), '-infinity'))", (agent_id, WINDOW_MINUTES, f"agent:{agent_id}"))).fetchone()
    return int(row[0])


async def engage(conn, scope: str, reason: str) -> bool:
    """True if this engaged the brake (it was off). Changes data only; the caller writes the audit entry last."""
    cur = await conn.execute(
        "INSERT INTO agent.brakes (scope, reason) VALUES (%s, %s) ON CONFLICT (scope) DO UPDATE "
        "SET engaged_at = now(), reason = EXCLUDED.reason, released_by = NULL, released_at = NULL "
        "WHERE agent.brakes.released_at IS NOT NULL RETURNING scope", (scope, reason))
    return await cur.fetchone() is not None


async def trip_if_needed(conn, agent_id: str) -> bool:
    spend = await recent_autonomous_spend(conn, agent_id)
    if spend >= TRIPWIRE_CENTS:
        return await engage(conn, f"agent:{agent_id}", f"autonomous refunds reached {spend} cents in "
                                                       f"{WINDOW_MINUTES} minutes")
    return False


async def pull(pool: AsyncConnectionPool, scope: str, reason: str, by: str) -> None:
    async with pool.connection() as conn:
        async with conn.transaction():
            await engage(conn, scope, f"{reason} (pulled by {by})")
            await append_audit_in_tx(conn, "brakes", "BRAKE_PULLED", {"scope": scope, "reason": reason, "by": by})


async def release(pool: AsyncConnectionPool, scope: str, released_by: str) -> bool:
    async with pool.connection() as conn:
        async with conn.transaction():
            row = await (await conn.execute(
                "UPDATE agent.brakes SET released_by = %s, released_at = now() WHERE scope = %s "
                "AND released_at IS NULL RETURNING scope", (released_by, scope))).fetchone()
            if row:
                await append_audit_in_tx(conn, "brakes", "BRAKE_RELEASED", {"scope": scope, "by": released_by})
    return row is not None
