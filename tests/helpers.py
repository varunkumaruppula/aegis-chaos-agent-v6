"""Small helpers shared by the v6 test files."""
from __future__ import annotations

import uuid

import httpx
import psycopg

from outbox_relay import process_one_outbox_row
from policy_gate import enqueue_refund_with_policy_gate
from tests.conftest import ADMIN_DSN, BANK_AUTH, BILLING_DIRECT, BILLING_PROXY_B


def refund(pool, guard, dispute_id: str, invoice_id: str, amount_cents: int, request_id: str | None = None,
           user_id: str = "alice", **extra):
    return enqueue_refund_with_policy_gate(
        pool, guard, user_id=user_id, agent_id="refund_bot", policy_id="default", dispute_id=dispute_id,
        invoice_id=invoice_id, request_id=request_id or f"req-{uuid.uuid4().hex[:8]}", amount_cents=amount_cents,
        **extra)


async def drain(pool, rounds: int = 60) -> list[str]:
    """Runs the relay until nothing is left to do. Returns every outcome."""
    outcomes = []
    async with httpx.AsyncClient(base_url=BILLING_PROXY_B, timeout=10.0) as client:
        for _ in range(rounds):
            outcome = await process_one_outbox_row(pool, client, "drain", lease_s=5.0, base_backoff_s=0.01)
            if outcome == "IDLE":
                break
            outcomes.append(outcome)
    return outcomes


async def insert_outbox_directly(pool, *, dispute_id: str, invoice_id: str, amount_cents: int,
                                 approval_id: str | None = None, user_id: str = "alice") -> str:
    """What someone holding the app's database rights can do: skip the gate and write a refund row."""
    row_id = str(uuid.uuid4())
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO agent.refund_outbox (id, idempotency_key, request_id, dispute_id, invoice_id, user_id, "
            "agent_id, amount_cents, approval_id, status) VALUES (%s, %s, %s, %s, %s, %s, 'refund_bot', %s, %s, 'PENDING')",
            (row_id, f"direct-{row_id[:12]}", f"req-{row_id[:8]}", dispute_id, invoice_id, user_id, amount_cents,
             approval_id))
        await conn.commit()
    return row_id


def bank_paid(dispute_id: str | None = None) -> int:
    with psycopg.connect(ADMIN_DSN) as conn:
        if dispute_id is None:
            return int(conn.execute("SELECT COALESCE(SUM(amount_cents), 0) FROM billing.refunds "
                                    "WHERE state <> 'failed'").fetchone()[0])
        return int(conn.execute("SELECT COALESCE(SUM(amount_cents), 0) FROM billing.refunds WHERE dispute_id = %s "
                                "AND state <> 'failed'", (dispute_id,)).fetchone()[0])


def statuses(pool_sql: str = "SELECT status, count(*) FROM agent.refund_outbox GROUP BY status") -> dict[str, int]:
    with psycopg.connect(ADMIN_DSN) as conn:
        return {r[0]: int(r[1]) for r in conn.execute(pool_sql).fetchall()}


def bank_admin(path: str, body: dict) -> dict:
    return httpx.post(f"{BILLING_DIRECT}{path}", json=body, headers=BANK_AUTH, timeout=10.0).json()
