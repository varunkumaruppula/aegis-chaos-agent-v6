"""Manager approvals the app cannot make by itself.

v4 let the app mint an approval token in a manager's name. Since v5 an approval is signed on the manager's own
device with a key the app never sees; the app keeps only public keys, which an administrator registers.

v6 (ideas 4, 21, 35):
- The approval names who started the refund, and a manager can never approve a refund they started.
- Each manager has a money limit, kept as an OpenFGA condition and checked live with the amount.
- A manager may sign with a passkey on their phone (people/webauthn.py) instead of a device key.
- When the agent asks for an approval, it assigns the request to managers drawn at random; only they may sign.
- Some requests are practice checks (fire drills) built to be refused. Approving one pays nothing and is counted.
"""
from __future__ import annotations

import json
import time
import uuid

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from psycopg_pool import AsyncConnectionPool

from audit_ledger import append_audit_in_tx
from openfga_client import OpenFgaGuard
from people.approval_core import MAX_APPROVAL_SECONDS, Approval, ApproverKey, signature_ok

__all__ = ["Approval", "ApprovalRejected", "approval_matches", "new_approval", "record_approval", "sign_approval",
           "use_approval", "MAX_APPROVAL_SECONDS"]


class ApprovalRejected(PermissionError):
    pass


def new_approval(*, dispute_id: str, invoice_id: str, request_id: str, amount_cents: int, approver_id: str,
                 ttl_seconds: int = 300, initiator_id: str = "alice") -> Approval:
    """Runs on the approver's device."""
    return Approval(f"apv_{uuid.uuid4().hex[:16]}", dispute_id, invoice_id, request_id, amount_cents, approver_id,
                    int(time.time()) + ttl_seconds, initiator_id)


def sign_approval(private_key: Ed25519PrivateKey, approval: Approval) -> str:
    """Runs on the approver's device, with a key that never leaves it."""
    return private_key.sign(approval.message()).hex()


async def approver_may_approve(fga: OpenFgaGuard, approver_id: str, amount_cents: int, policy_id: str) -> bool:
    """The live role, with the manager's limit as an OpenFGA condition on the amount."""
    return await fga.check_single(f"user:{approver_id}", "approver", f"refund_policy:{policy_id}",
                                  context={"amount_cents": amount_cents})


async def _key(conn, approver_id: str) -> ApproverKey | None:
    row = await (await conn.execute(
        "SELECT approver_id, key_type, public_key_hex, rp_id, limit_cents FROM agent.approver_keys "
        "WHERE approver_id = %s AND revoked_at IS NULL", (approver_id,))).fetchone()
    return ApproverKey(row[0], row[1], row[2], row[3], int(row[4])) if row else None


async def record_approval(pool: AsyncConnectionPool, fga: OpenFgaGuard, approval: Approval, signature_hex: str,
                          *, policy_id: str, webauthn_json: str | None = None) -> str:
    """Stores an approval after checking the approver's live role and limit, that they did not start the refund,
    the assignment, the signature and the time window."""
    if approval.approver_id == approval.initiator_id:
        raise ApprovalRejected("approver_is_initiator: a manager cannot approve a refund they started")
    if not await approver_may_approve(fga, approval.approver_id, approval.amount_cents, policy_id):
        raise ApprovalRejected(f"{approval.approver_id} may not approve {approval.amount_cents} cents under {policy_id}")
    drill_failed = False
    async with pool.connection() as conn:
        async with conn.transaction():
            request = await (await conn.execute(
                "SELECT request_ref, assigned_to, is_drill FROM agent.approval_requests WHERE dispute_id = %s "
                "AND request_id = %s AND status IN ('OPEN', 'APPROVED') ORDER BY created_at DESC LIMIT 1",
                (approval.dispute_id, approval.request_id))).fetchone()
            if request is not None and approval.approver_id not in request[1]:
                raise ApprovalRejected("not_assigned_to_this_request")
            if request is not None and request[2]:
                await conn.execute("UPDATE agent.approval_requests SET status = 'DRILL_FAILED' WHERE request_ref = %s",
                                   (request[0],))
                await append_audit_in_tx(conn, approval.dispute_id, "DRILL_FAILED", {
                    "request_ref": request[0], "approver_id": approval.approver_id})
                drill_failed = True
            else:
                await _store_checked_approval(conn, approval, signature_hex, webauthn_json, request)
    if drill_failed:
        raise ApprovalRejected("practice_check: this request was a fire drill built to be refused; nothing was paid")
    return approval.approval_id


async def _store_checked_approval(conn, approval: Approval, signature_hex: str, webauthn_json: str | None,
                                  request) -> None:
    key = await _key(conn, approval.approver_id)
    row = await (await conn.execute(
        "SELECT COALESCE(MAX(sign_count), 0), EXTRACT(EPOCH FROM now())::bigint FROM agent.approvals "
        "WHERE approver_id = %s", (approval.approver_id,))).fetchone()
    last_count, now = int(row[0]), int(row[1])
    ok, why, count = (False, "no_registered_key", 0) if key is None else signature_ok(
        key, approval, signature_hex, webauthn_json, previous_sign_count=last_count)
    if not ok:
        raise ApprovalRejected(f"approval_signature_invalid: {why}")
    if not now < approval.expires_epoch <= now + MAX_APPROVAL_SECONDS:
        raise ApprovalRejected("approval_outside_time_window")
    await conn.execute(
        "INSERT INTO agent.approvals (approval_id, dispute_id, invoice_id, request_id, amount_cents, "
        "approver_id, initiator_id, expires_epoch, signature_hex, webauthn_json, sign_count) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (approval.approval_id, approval.dispute_id, approval.invoice_id, approval.request_id,
         approval.amount_cents, approval.approver_id, approval.initiator_id, approval.expires_epoch,
         signature_hex, webauthn_json, count))
    if request is not None:
        await conn.execute("UPDATE agent.approval_requests SET status = 'APPROVED' WHERE request_ref = %s",
                           (request[0],))
    await append_audit_in_tx(conn, approval.dispute_id, "APPROVAL_RECORDED", {
        "approval_id": approval.approval_id, "approver_id": approval.approver_id,
        "initiator_id": approval.initiator_id, "request_id": approval.request_id,
        "invoice_id": approval.invoice_id, "amount_cents": approval.amount_cents,
        "key_type": key.key_type if key else None})


async def approval_matches(conn, approval_id: str, *, dispute_id: str, invoice_id: str, request_id: str,
                           amount_cents: int) -> tuple[str, str] | None:
    """(approver id, initiator named in the approval), if this approval is for exactly this refund and its
    signature still checks out. Checked again here, not only when recorded: a row written straight into the
    table with the app's database rights has no valid signature."""
    row = await (await conn.execute(
        "SELECT a.dispute_id, a.invoice_id, a.request_id, a.amount_cents, a.approver_id, a.expires_epoch, "
        "a.initiator_id, a.signature_hex, a.webauthn_json, a.sign_count, k.key_type, k.public_key_hex, k.rp_id, "
        "k.limit_cents FROM agent.approvals a JOIN agent.approver_keys k USING (approver_id) "
        "WHERE a.approval_id = %s AND k.revoked_at IS NULL", (approval_id,))).fetchone()
    if row is None:
        return None
    approval = Approval(approval_id, row[0], row[1], row[2], int(row[3]), row[4], int(row[5]), row[6])
    if (approval.dispute_id, approval.invoice_id, approval.request_id, approval.amount_cents) != (
            dispute_id, invoice_id, request_id, amount_cents):
        return None
    key = ApproverKey(row[4], row[10], row[11], row[12], int(row[13]))
    ok, _, _ = signature_ok(key, approval, row[7], row[8], previous_sign_count=max(0, int(row[9]) - 1))
    return (approval.approver_id, approval.initiator_id) if ok else None


async def use_approval(conn, approval_id: str) -> bool:
    """Marks the approval used. False if it was used already or has expired by the database's clock."""
    cur = await conn.execute(
        "UPDATE agent.approvals SET used_at = now() WHERE approval_id = %s AND used_at IS NULL "
        "AND expires_epoch > EXTRACT(EPOCH FROM now()) RETURNING approval_id",
        (approval_id,),
    )
    return await cur.fetchone() is not None


def approval_request_facts(facts: dict) -> str:
    return json.dumps(facts, sort_keys=True)
