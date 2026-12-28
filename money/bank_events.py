"""Reading the bank's event feed (ideas 7 and 26).

Real banks send each event at least once, sometimes twice, and not always in order. So every event is kept
once (by its id), and per refund or dispute only a newer event changes anything (each event carries the
object's full new state, so the newest one is enough even if one in between went missing).

What the events do:
- A refund succeeded: the refund is COMMITTED and its hold posted, also for one that waited for a person
  because its answer never arrived (so NEEDS_HUMAN settles itself when the bank knows).
- A refund failed, before or after succeeding: REVERSED, the hold voided or reversed, the budget given back,
  and a person asked to pay the customer another way.
- The bank refunded through a pre-dispute rule, or lost a chargeback: the money is booked in the ledger as the
  bank's, so the invoice's ceiling counts it, and any agent refund not yet paid is cancelled to make room.
- A dispute opened: recorded, so the gate refuses refunds on that invoice while the bank handles it. For a
  card-absent fraud dispute (Visa 10.4), the Compelling Evidence 3.0 packet is gathered at once from the bank's
  history of that card (idea 27), stored with the dispute and put in front of the person who answers it.
"""
from __future__ import annotations

import json
from typing import Any

import httpx
from psycopg_pool import AsyncConnectionPool

from audit_ledger import append_audit_in_tx
from money import ledger
from money.evidence import build_packet
from people.review_queue import send_to_person
from policy_gate import credit_autonomous_buckets

CURSOR = "__cursor__"
CE3_REASON_CODES = {"10.4"}  # Visa: other fraud, card-absent environment; where Compelling Evidence 3.0 applies


async def gather_ce3(bank: httpx.AsyncClient, api_key: str, charge_id: str) -> dict[str, Any]:
    """The CE 3.0 packet for one disputed charge, from the bank's history of the same card. Never raises: if
    the bank cannot be asked, the person sees that and can ask again."""
    try:
        resp = await bank.get("/charges", params={"charge_id": charge_id},
                              headers={"Authorization": f"Bearer {api_key}"})
        resp.raise_for_status()
        history = resp.json()["charges"]
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        return {"gathered": False, "why": f"could not read the card's history: {type(exc).__name__}"}
    disputed = next((c for c in history if c["charge_id"] == charge_id), None)
    if disputed is None:
        return {"gathered": False, "why": "the disputed charge is not in the bank's history"}
    packet = build_packet(disputed, history)
    return {"gathered": True, "qualifies": packet.qualifies, "summary": packet.summary(),
            "prior_charge_ids": [p["charge_id"] for p in packet.prior]}


async def _customer(conn, invoice_id: str) -> str:
    row = await (await conn.execute("SELECT customer_ref FROM agent.invoices WHERE invoice_id = %s",
                                    (invoice_id,))).fetchone()
    return row[0] if row else "cust-unknown"


async def _make_room(conn, invoice_id: str, amount_cents: int) -> list[str]:
    """The bank already gave money back on this invoice. Cancel agent refunds it has not paid, newest first,
    until the bank's refund fits under the invoice's ceiling. The bank refuses those anyway: it never refunds
    more than the charge."""
    row = await (await conn.execute("SELECT limit_cents FROM agent.ledger_accounts WHERE account_id = %s",
                                    (ledger.invoice_account(invoice_id),))).fetchone()
    limit = int(row[0]) if row else 0
    cancelled = []
    for out in await (await conn.execute(
            "SELECT id, amount_cents, ledger_transfer_id, approval_id, bulk_mandate_id, agent_id, user_id, dispute_id "
            "FROM agent.refund_outbox WHERE invoice_id = %s AND status IN ('PENDING', 'DISPATCHING', 'RECONCILING', "
            "'NEEDS_HUMAN') ORDER BY created_at DESC", (invoice_id,))).fetchall():
        if await ledger.used_on_invoice(conn, invoice_id) + amount_cents <= limit:
            break
        await conn.execute(
            "UPDATE agent.refund_outbox SET status = 'FAILED_TERMINAL', last_error = 'the bank refunded through the "
            "dispute channel first', fence_version = nextval('agent.fence_token_seq'), updated_at = now() "
            "WHERE id = %s", (out[0],))
        await ledger.void(conn, out[2] and str(out[2]))
        if out[3] is None and out[4] is None:
            await credit_autonomous_buckets(conn, out[5], out[6], int(out[1]))
        cancelled.append(str(out[0]))
    return cancelled


async def _apply_refund(conn, p: dict[str, Any]) -> list[tuple[str, str, dict]]:
    """Returns the audit entries to write (last, after all data changes)."""
    audits: list[tuple[str, str, dict]] = []
    if p["channel"] != "api":
        if p["state"] == "succeeded":
            cancelled = await _make_room(conn, p["invoice_id"], int(p["amount_cents"]))
            if await ledger.posted_by_bank(conn, invoice_id=p["invoice_id"], customer_ref=await _customer(
                    conn, p["invoice_id"]), amount_cents=int(p["amount_cents"]), ref=f"bank:{p['refund_id']}",
                    source="bank_rdr"):
                audits.append((p["dispute_id"], "BANK_REFUNDED_BY_ITSELF", {
                    "refund_id": p["refund_id"], "channel": p["channel"], "amount_cents": p["amount_cents"],
                    "agent_refunds_cancelled": cancelled}))
        return audits
    row = await (await conn.execute(
        "SELECT id, status, ledger_transfer_id, approval_id, bulk_mandate_id, agent_id, user_id, amount_cents, "
        "request_id FROM agent.refund_outbox WHERE idempotency_key = %s FOR UPDATE", (p["idempotency_key"],))).fetchone()
    if row is None:
        return [(p["dispute_id"], "BANK_REFUND_UNKNOWN_HERE", {"refund_id": p["refund_id"]})]
    out_id, status, transfer = str(row[0]), row[1], row[2] and str(row[2])
    if p["state"] == "succeeded" and status not in ("COMMITTED", "REVERSED", "FAILED_TERMINAL"):
        await conn.execute(
            "UPDATE agent.refund_outbox SET status = 'COMMITTED', remote_refund_id = %s, lease_expires_at = NULL, "
            "fence_version = nextval('agent.fence_token_seq'), updated_at = now() WHERE id = %s",
            (p["refund_id"], out_id))
        await ledger.post(conn, transfer)
        audits.append((p["dispute_id"], "OUTBOX_COMMITTED_BY_BANK_EVENT", {"id": out_id, "was": status}))
    elif p["state"] == "failed" and status not in ("REVERSED", "FAILED_TERMINAL"):
        await conn.execute(
            "UPDATE agent.refund_outbox SET status = 'REVERSED', last_error = %s, lease_expires_at = NULL, "
            "fence_version = nextval('agent.fence_token_seq'), updated_at = now() WHERE id = %s",
            (f"bank: {p['failure_reason']}", out_id))
        await ledger.reverse(conn, transfer)
        if row[3] is None and row[4] is None:
            await credit_autonomous_buckets(conn, row[5], row[6], int(row[7]))
        await send_to_person(conn, dispute_id=p["dispute_id"], customer_ref=await _customer(conn, p["invoice_id"]),
                             invoice_id=p["invoice_id"], ticket_id=row[8],
                             reason=f"bank_could_not_pay: {p['failure_reason']}",
                             facts={"amount_cents": int(row[7]), "outbox_id": out_id, "was": status})
        audits.append((p["dispute_id"], "OUTBOX_REVERSED", {"id": out_id, "was": status,
                                                            "reason": p["failure_reason"]}))
    return audits


async def _apply_dispute(conn, p: dict[str, Any], evidence: dict[str, Any] | None = None) -> list[tuple[str, str, dict]]:
    await conn.execute(
        "INSERT INTO agent.bank_disputes (dispute_ref, invoice_id, amount_cents, reason_code, state, evidence_json) "
        "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (dispute_ref) DO UPDATE SET state = EXCLUDED.state, "
        "evidence_json = COALESCE(EXCLUDED.evidence_json, agent.bank_disputes.evidence_json), updated_at = now()",
        (p["dispute_ref"], p["invoice_id"], p["amount_cents"], p["reason_code"],
         p["state"] if p["state"] in ("OPEN", "RDR_REFUNDED", "WON", "LOST") else "CLOSED",
         json.dumps(evidence, sort_keys=True) if evidence else None))
    audits = [(p["dispute_id"], f"BANK_DISPUTE_{p['state']}", {"dispute_ref": p["dispute_ref"],
                                                               "reason_code": p["reason_code"]})]
    if p["state"] == "LOST":
        await _make_room(conn, p["invoice_id"], int(p["amount_cents"]))
        await ledger.posted_by_bank(conn, invoice_id=p["invoice_id"], customer_ref=await _customer(conn, p["invoice_id"]),
                                    amount_cents=int(p["amount_cents"]), ref=f"chargeback:{p['dispute_ref']}",
                                    source="bank_chargeback")
    if p["state"] == "OPEN":
        facts = {"dispute_ref": p["dispute_ref"], "amount_cents": p["amount_cents"]}
        if evidence is not None:
            facts["compelling_evidence_3"] = evidence
            audits.append((p["dispute_id"], "CE3_PACKET_GATHERED" if evidence.get("gathered") else "CE3_PACKET_MISSING",
                           {"dispute_ref": p["dispute_ref"], "qualifies": bool(evidence.get("qualifies")),
                            "prior_charge_ids": evidence.get("prior_charge_ids", [])}))
        await send_to_person(conn, dispute_id=p["dispute_id"], customer_ref=await _customer(conn, p["invoice_id"]),
                             invoice_id=p["invoice_id"], reason=f"bank_dispute_opened: {p['reason_code']}", facts=facts)
    return audits


async def pull_bank_events(pool: AsyncConnectionPool, bank: httpx.AsyncClient, *, api_key: str,
                           limit: int = 100) -> dict[str, int]:
    counts = {"applied": 0, "duplicate": 0, "stale": 0}
    async with pool.connection() as conn:
        row = await (await conn.execute("SELECT last_seq FROM agent.bank_object_state WHERE object_id = %s",
                                        (CURSOR,))).fetchone()
    cursor = int(row[0]) if row else 0
    resp = await bank.get("/events", params={"after": cursor, "limit": limit},
                          headers={"Authorization": f"Bearer {api_key}"})
    resp.raise_for_status()
    events = resp.json()["events"]
    for ev in events:
        p = ev["payload"]
        evidence = None
        if (ev["event_type"] == "dispute.updated" and p.get("state") == "OPEN"
                and p.get("reason_code") in CE3_REASON_CODES and p.get("charge_id")):
            evidence = await gather_ce3(bank, api_key, p["charge_id"])  # asked before the transaction opens
        async with pool.connection() as conn:
            async with conn.transaction():
                fresh = await (await conn.execute(
                    "INSERT INTO agent.bank_events_seen (event_id, object_id, object_seq, event_type) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING event_id",
                    (ev["event_id"], ev["object_id"], ev["object_seq"], ev["event_type"]))).fetchone()
                if fresh is None:
                    counts["duplicate"] += 1
                    continue
                last = await (await conn.execute("SELECT last_seq FROM agent.bank_object_state WHERE object_id = %s "
                                                 "FOR UPDATE", (ev["object_id"],))).fetchone()
                if last is not None and int(ev["object_seq"]) <= int(last[0]):
                    counts["stale"] += 1
                    continue
                await conn.execute(
                    "INSERT INTO agent.bank_object_state (object_id, last_seq, state) VALUES (%s, %s, %s) "
                    "ON CONFLICT (object_id) DO UPDATE SET last_seq = EXCLUDED.last_seq, state = EXCLUDED.state",
                    (ev["object_id"], ev["object_seq"], ev["payload"].get("state", "")))
                changes = (await _apply_refund(conn, p) if ev["event_type"] == "refund.updated"
                           else await _apply_dispute(conn, p, evidence))
                for stream, kind, payload in changes:
                    await append_audit_in_tx(conn, stream, kind, {**payload, "event_id": ev["event_id"]})
                counts["applied"] += 1
    if events:
        async with pool.connection() as conn:
            await conn.execute("INSERT INTO agent.bank_object_state (object_id, last_seq, state) VALUES (%s, %s, "
                               "'cursor') ON CONFLICT (object_id) DO UPDATE SET last_seq = GREATEST("
                               "agent.bank_object_state.last_seq, EXCLUDED.last_seq)",
                               (CURSOR, max(int(e["seq"]) for e in events)))
            await conn.commit()
    return counts


def describe(counts: dict[str, int]) -> str:
    return json.dumps(counts, sort_keys=True)
