"""The relay: takes refunds from the outbox to the bank, safely under crashes, timeouts and slow workers.

v6: before paying, the relay asks the vault for a permission slip (the vault checks again, on its own) and
sends it with the refund. The bank may answer "succeeded" or "pending"; a pending refund is finished later by
the bank's event feed (money/bank_events.py). Every outcome is booked in the ledger: paid holds are posted,
refused ones voided.
"""
from __future__ import annotations

import os
import time

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from audit_ledger import append_audit_in_tx
from money import ledger
from money.slips import SignedSlip, narrow, public_hex
from people.review_queue import send_to_person
from policy_gate import credit_autonomous_buckets

VAULT_URL = os.environ.get("AEGIS_VAULT_URL", "http://localhost:9100")
BANK_API_KEY = os.environ.get("AEGIS_BANK_API_KEY", "sk_test_aegis_merchant_demo")
NARROWED_FOR_SECONDS = 10 * 60


def relay_holder_key() -> Ed25519PrivateKey | None:
    """The relay's own key (idea 12): slips are bound to it, so a slip read from the database is useless alone.
    From AEGIS_RELAY_HOLDER_KEY_HEX (a 32-byte seed kept in the relay's secret store, never in the database)."""
    seed = os.environ.get("AEGIS_RELAY_HOLDER_KEY_HEX")
    return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(seed)) if seed else None

CLAIM_SQL = """
WITH candidate AS (
    SELECT id
    FROM agent.refund_outbox
    WHERE (status = 'PENDING' AND next_attempt_at <= now())
       OR (status IN ('DISPATCHING', 'RECONCILING')
           AND next_attempt_at <= now()
           AND (lease_expires_at IS NULL OR lease_expires_at < now()))
    ORDER BY next_attempt_at ASC, updated_at ASC
    FOR UPDATE SKIP LOCKED
    LIMIT 1
)
UPDATE agent.refund_outbox o
SET status           = CASE WHEN o.attempts = 0 THEN 'DISPATCHING' ELSE 'RECONCILING' END,
    lease_owner      = %(worker_id)s,
    lease_expires_at = now() + make_interval(secs => %(lease_s)s),
    fence_version    = nextval('agent.fence_token_seq'),
    attempts         = o.attempts + 1,
    updated_at       = now()
FROM candidate
WHERE o.id = candidate.id
RETURNING o.*;
"""

FENCED_COMMIT_SQL = """
UPDATE agent.refund_outbox
SET status           = %(status)s,
    remote_refund_id = %(remote_refund_id)s,
    lease_expires_at = NULL,
    last_error       = NULL,
    fence_version    = nextval('agent.fence_token_seq'),
    updated_at       = now()
WHERE id = %(id)s AND fence_version = %(expected_fence)s;
"""

FENCED_TERMINAL_SQL = """
UPDATE agent.refund_outbox
SET status           = 'FAILED_TERMINAL',
    lease_expires_at = NULL,
    last_error       = %(err)s,
    fence_version    = nextval('agent.fence_token_seq'),
    updated_at       = now()
WHERE id = %(id)s AND fence_version = %(expected_fence)s;
"""

FENCED_PARK_SQL = """
UPDATE agent.refund_outbox
SET status           = 'NEEDS_HUMAN',
    lease_expires_at = NULL,
    last_error       = %(err)s,
    fence_version    = nextval('agent.fence_token_seq'),
    updated_at       = now()
WHERE id = %(id)s AND fence_version = %(expected_fence)s;
"""

FENCED_BACKOFF_SQL = """
UPDATE agent.refund_outbox
SET status           = 'RECONCILING',
    lease_expires_at = NULL,
    next_attempt_at  = now() + make_interval(secs => %(backoff_s)s),
    last_error       = %(err)s,
    fence_version    = nextval('agent.fence_token_seq'),
    updated_at       = now()
WHERE id = %(id)s AND fence_version = %(expected_fence)s;
"""

FENCED_SLIP_SQL = """
UPDATE agent.refund_outbox
SET slip_json = %(slip_b64)s, slip_signature_hex = %(sig)s, slip_pq_signature_hex = %(pq)s, updated_at = now()
WHERE id = %(id)s AND fence_version = %(expected_fence)s;
"""


class _VaultRefused(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _is_permanent_4xx(code: int) -> bool:
    return 400 <= code < 500 and code not in (408, 409, 429)


def _autonomous(row: dict) -> bool:
    return row["approval_id"] is None and row.get("bulk_mandate_id") is None


async def _give_up(pool: AsyncConnectionPool, row: dict, fence: int, err: str, audit: dict, *,
                   reason: str = "bank_refused") -> str:
    """No money moved and none will: FAILED_TERMINAL, the hold voided, the budget back, and a person told."""
    async with pool.connection() as conn:
        async with conn.transaction():
            cur = await conn.execute(FENCED_TERMINAL_SQL, {"id": row["id"], "expected_fence": fence, "err": err})
            if not cur.rowcount:
                return "LOCAL_FENCE_LOST"
            await ledger.void(conn, row.get("ledger_transfer_id") and str(row["ledger_transfer_id"]))
            if _autonomous(row):
                await credit_autonomous_buckets(conn, row["agent_id"], row["user_id"], row["amount_cents"])
            cust = await (await conn.execute("SELECT customer_ref FROM agent.invoices WHERE invoice_id = %s",
                                             (row["invoice_id"],))).fetchone()
            await send_to_person(conn, dispute_id=row["dispute_id"], customer_ref=cust[0] if cust else "cust-unknown",
                                 invoice_id=row["invoice_id"], ticket_id=row["request_id"], reason=f"{reason}: {err[:200]}",
                                 facts={"amount_cents": row["amount_cents"], "outbox_id": str(row["id"])})
            await append_audit_in_tx(conn, row["dispute_id"], "OUTBOX_TERMINAL", {"id": str(row["id"]), **audit})
            return "FAILED_TERMINAL"


async def _park_for_a_person(pool: AsyncConnectionPool, row: dict, fence: int, err: str) -> str:
    """Out of attempts without an answer. The bank may have paid, so this is not a failure: NEEDS_HUMAN, the hold
    stays, and the budget is not given back. The bank's event feed or the nightly reconciliation settles it
    later. v4 marked such refunds FAILED_TERMINAL, even when the customer had been paid."""
    async with pool.connection() as conn:
        async with conn.transaction():
            cur = await conn.execute(FENCED_PARK_SQL, {"id": row["id"], "expected_fence": fence, "err": err})
            if not cur.rowcount:
                return "LOCAL_FENCE_LOST"
            await append_audit_in_tx(conn, row["dispute_id"], "OUTBOX_NEEDS_HUMAN", {"id": str(row["id"]), "err": err})
            return "NEEDS_HUMAN"


async def _slip_for(pool: AsyncConnectionPool, row: dict, fence: int, vault: httpx.AsyncClient,
                    holder: Ed25519PrivateKey | None = None) -> dict | None:
    """The row's permission slip, asking the vault for one the first time. None if this worker lost the row."""
    if row.get("slip_json"):
        return {"slip_b64": row["slip_json"], "sig_hex": row["slip_signature_hex"],
                "pq_sig_hex": row["slip_pq_signature_hex"]}
    approval_ids = [a for a in (row["approval_id"], row.get("second_approval_id")) if a]
    resp = await vault.post("/slips", json={
        "idempotency_key": row["idempotency_key"], "dispute_id": row["dispute_id"], "invoice_id": row["invoice_id"],
        "request_id": row["request_id"], "initiator_id": row["user_id"], "amount_cents": row["amount_cents"],
        "approval_ids": approval_ids, "bulk_mandate_id": row.get("bulk_mandate_id"),
        "holder_pub_hex": public_hex(holder) if holder else ""})
    if resp.status_code in (403, 409, 422):
        raise _VaultRefused(resp.json().get("detail", resp.text))
    resp.raise_for_status()
    slip = resp.json()
    async with pool.connection() as conn:
        cur = await conn.execute(FENCED_SLIP_SQL, {"id": row["id"], "expected_fence": fence, "slip_b64": slip["slip_b64"],
                                                   "sig": slip["sig_hex"], "pq": slip["pq_sig_hex"]})
        await conn.commit()
    return slip if cur.rowcount else None


async def process_one_outbox_row(
    pool: AsyncConnectionPool,
    http_client: httpx.AsyncClient,
    worker_id: str,
    lease_s: float = 15.0,
    base_backoff_s: float = 1.0,
    vault_client: httpx.AsyncClient | None = None,
    holder: Ed25519PrivateKey | None = None,
) -> str:
    holder = holder or relay_holder_key()
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(CLAIM_SQL, {"worker_id": worker_id, "lease_s": lease_s})
            row = await cur.fetchone()
        await conn.commit()

    if not row:
        return "IDLE"

    dispute_id = row["dispute_id"]
    idem_key = row["idempotency_key"]
    fence = int(row["fence_version"])
    out_of_attempts = row["attempts"] > row["max_attempts"]
    auth = {"Authorization": f"Bearer {BANK_API_KEY}"}

    remote_id: str | None = None
    state = "succeeded"
    try:
        if row["attempts"] > 1:
            chk = await http_client.get("/refunds", params={"idempotency_key": idem_key}, headers=auth)
            if chk.status_code == 200:
                remote_id, state = chk.json()["remote_refund_id"], chk.json()["state"]
            elif chk.status_code != 404:
                chk.raise_for_status()
            elif out_of_attempts:
                return await _park_for_a_person(pool, row, fence, "max_attempts_exceeded_after_crash")

        if remote_id is None:
            if vault_client is None:
                async with httpx.AsyncClient(base_url=VAULT_URL, timeout=10.0) as vault:
                    slip = await _slip_for(pool, row, fence, vault, holder)
            else:
                slip = await _slip_for(pool, row, fence, vault_client, holder)
            if slip is None:
                return "LOCAL_FENCE_LOST"
            signed = SignedSlip(slip["slip_b64"], slip["sig_hex"], slip["pq_sig_hex"])
            blocks = (narrow(signed, holder, not_after=int(time.time()) + NARROWED_FOR_SECONDS, channel="api")
                      if holder and signed.slip.holder_pub_hex else [])
            resp = await http_client.post(
                "/refunds",
                headers={"Idempotency-Key": idem_key, "X-Fence-Token": str(fence), **auth},
                json={"dispute_id": dispute_id, "invoice_id": row["invoice_id"], "amount_cents": row["amount_cents"],
                      "slip_b64": slip["slip_b64"], "slip_sig_hex": slip["sig_hex"],
                      "slip_pq_sig_hex": slip["pq_sig_hex"], "slip_blocks": blocks},
            )
            if resp.status_code == 409:
                return "REMOTE_FENCE_REJECTED"
            if _is_permanent_4xx(resp.status_code):
                return await _give_up(pool, row, fence, f"HTTP {resp.status_code}: {resp.text}", {"http": resp.status_code})
            resp.raise_for_status()
            remote_id, state = resp.json()["remote_refund_id"], resp.json()["state"]

    except _VaultRefused as refused:
        return await _give_up(pool, row, fence, f"vault refused: {refused.reason}", {"vault": refused.reason},
                              reason="vault_refused")
    except (httpx.HTTPError, httpx.TimeoutException) as exc:
        if row["attempts"] >= row["max_attempts"]:
            return await _park_for_a_person(pool, row, fence, f"max_attempts: {exc!r}")
        async with pool.connection() as conn:
            async with conn.transaction():
                backoff_s = base_backoff_s * (2 ** (row["attempts"] - 1))
                cur = await conn.execute(
                    FENCED_BACKOFF_SQL,
                    {"id": row["id"], "expected_fence": fence, "backoff_s": backoff_s, "err": repr(exc)},
                )
                return "BACKOFF_SCHEDULED" if cur.rowcount else "LOCAL_FENCE_LOST"

    status = "COMMITTED" if state == "succeeded" else "BANK_PENDING"  # pending or failed: the event feed finishes it
    async with pool.connection() as conn:
        async with conn.transaction():
            cur = await conn.execute(
                FENCED_COMMIT_SQL,
                {"id": row["id"], "remote_refund_id": remote_id, "expected_fence": fence, "status": status},
            )
            if cur.rowcount:
                if status == "COMMITTED":
                    await ledger.post(conn, row.get("ledger_transfer_id") and str(row["ledger_transfer_id"]))
                await append_audit_in_tx(conn, dispute_id, f"OUTBOX_{status}", {
                    "id": str(row["id"]),
                    "remote_refund_id": remote_id,
                    "fence_token": fence,
                })
                return status
            return "LOCAL_FENCE_LOST"
