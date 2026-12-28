"""Nightly reconciliation (idea 7): compare what the agent believes with what the bank says, and fix what is safe.

- A refund waiting for a person (NEEDS_HUMAN) that the bank did pay: settled as COMMITTED.
- One the bank never saw: safe to send again, because the bank pays at most once per request key; it goes back
  to the queue.
- A refund pending at the bank that has since succeeded or failed: finished as the event feed would.
- Anything that cannot be explained (money out that the agent calls failed, a refund the agent never asked for,
  different amounts) is an alarm for a person; nothing is changed automatically.
"""
from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
from psycopg_pool import AsyncConnectionPool

from audit_ledger import append_audit_in_tx
from money import ledger


async def reconcile(pool: AsyncConnectionPool, bank: httpx.AsyncClient, *, api_key: str) -> dict[str, Any]:
    resp = await bank.get("/refunds/all", headers={"Authorization": f"Bearer {api_key}"})
    resp.raise_for_status()
    at_bank = {r["idempotency_key"]: r for r in resp.json()["refunds"] if r["channel"] == "api"}
    report: dict[str, list] = {"settled_as_paid": [], "sent_again": [], "alarms": []}
    async with pool.connection() as conn:
        async with conn.transaction():
            rows = await (await conn.execute(
                "SELECT id, idempotency_key, status, amount_cents, ledger_transfer_id, dispute_id "
                "FROM agent.refund_outbox FOR UPDATE")).fetchall()
            ours = set()
            for out_id, key, status, amount, transfer_uuid, _dispute in rows:
                ours.add(key)
                b = at_bank.get(key)
                transfer = transfer_uuid and str(transfer_uuid)
                if b is not None and int(b["amount_cents"]) != int(amount):
                    report["alarms"].append({"id": str(out_id), "problem": "amounts differ", "here": amount,
                                             "bank": b["amount_cents"]})
                elif status in ("NEEDS_HUMAN", "BANK_PENDING") and b is not None and b["state"] == "succeeded":
                    await conn.execute(
                        "UPDATE agent.refund_outbox SET status = 'COMMITTED', remote_refund_id = %s, "
                        "fence_version = nextval('agent.fence_token_seq'), updated_at = now() WHERE id = %s",
                        (b["remote_refund_id"], out_id))
                    await ledger.post(conn, transfer)
                    report["settled_as_paid"].append(str(out_id))
                elif status == "NEEDS_HUMAN" and b is None:
                    await conn.execute(
                        "UPDATE agent.refund_outbox SET status = 'PENDING', attempts = 0, next_attempt_at = now(), "
                        "lease_expires_at = NULL, fence_version = nextval('agent.fence_token_seq'), updated_at = now() "
                        "WHERE id = %s", (out_id,))
                    report["sent_again"].append(str(out_id))
                elif status == "COMMITTED" and (b is None or b["state"] == "failed"):
                    report["alarms"].append({"id": str(out_id), "problem": "done here, not paid at the bank",
                                             "bank_state": b and b["state"]})
                elif status == "FAILED_TERMINAL" and b is not None and b["state"] != "failed":
                    report["alarms"].append({"id": str(out_id), "problem": "called failed here, paid at the bank"})
            for key, b in at_bank.items():
                if key not in ours:
                    report["alarms"].append({"bank_refund": b["remote_refund_id"], "problem": "unknown here"})
            await conn.execute("INSERT INTO agent.reconciliation_runs (run_id, report_json) VALUES (%s, %s)",
                               (str(uuid.uuid4()), json.dumps(report, sort_keys=True)))
            if any(report.values()):
                await append_audit_in_tx(conn, "reconciliation", "RECONCILED", {k: len(v) for k, v in report.items()})
    return report
