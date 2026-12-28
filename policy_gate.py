"""The gate every refund passes before money can move.

Permissions come live from OpenFGA. Facts about the invoice, the approvals, the brake, the bank's disputes and
the hourly budget come from Postgres inside one transaction. One pure function (policy_spec.py) decides, both
here and in the agent's early check. The refund's money is held in the ledger in the same transaction.

The gate is the app's own check. Since v6 it is not the last one: the bank pays only with a slip signed by the
vault, which checks the approvals and the money limits again, outside this app (vault_service/app.py).

Known window: permissions are checked a few milliseconds before the transaction commits. A permission taken
away inside that window is not caught for this one refund. Holding database locks across network calls to
OpenFGA would close it, at the price of slow commits for everyone.
"""
from __future__ import annotations

import hashlib
import json
import struct
import uuid
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from psycopg_pool import AsyncConnectionPool

from approvals import approval_matches, approver_may_approve, use_approval
from audit_ledger import append_audit_in_tx, append_audit_standalone
from intake.store import ticket_text_in
from money import brake, ledger
from openfga_client import OpenFgaGuard
from ops.rule_drafting import signed_auto_cap
from policy_spec import (AUTO_APPROVE_CAP_CENTS, CommitFacts, evaluate_commit_decision, money_amounts_in_order,
                         needs_a_person, needs_two_people)
from trust.shred import CustomerForgotten

AGENT_BUCKET_CAP_CENTS = 100_000.0
USER_BUCKET_CAP_CENTS = 150_000.0
BUCKET_REFILL_WINDOW_S = 3600.0

# Uses Postgres clock_timestamp() exclusively — immune to cross-pod clock skew
DEBIT_BUCKET_SQL = """
WITH ts AS (SELECT EXTRACT(EPOCH FROM clock_timestamp()) AS now_epoch)
INSERT INTO agent.velocity_buckets (scope_key, tokens_cents, last_refill_epoch)
SELECT %(scope_key)s, %(capacity)s - %(cost)s, ts.now_epoch
FROM ts
ON CONFLICT (scope_key) DO UPDATE
SET tokens_cents = LEAST(
        %(capacity)s,
        agent.velocity_buckets.tokens_cents
        + GREATEST(0.0, EXCLUDED.last_refill_epoch - agent.velocity_buckets.last_refill_epoch) * %(rate)s
    ) - %(cost)s,
    last_refill_epoch = GREATEST(agent.velocity_buckets.last_refill_epoch, EXCLUDED.last_refill_epoch)
WHERE LEAST(
        %(capacity)s,
        agent.velocity_buckets.tokens_cents
        + GREATEST(0.0, EXCLUDED.last_refill_epoch - agent.velocity_buckets.last_refill_epoch) * %(rate)s
    ) >= %(cost)s
RETURNING tokens_cents;
"""

CREDIT_BUCKET_SQL = """
UPDATE agent.velocity_buckets
SET tokens_cents = LEAST(%(capacity)s, tokens_cents + %(amount)s)
WHERE scope_key = %(scope_key)s;
"""


class PolicyViolationError(PermissionError):
    pass


class _Denied(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class PreflightResult:
    decision: str  # "ALLOW_NOW" | "REQUIRE_APPROVAL" | "DENY"
    reason: str


@dataclass(frozen=True)
class LivePermissions:
    user_is_initiator: bool
    agent_is_executor: bool
    evidence_all_authorized: bool

    @property
    def all_granted(self) -> bool:
        return self.user_is_initiator and self.agent_is_executor and self.evidence_all_authorized


@dataclass(frozen=True)
class SignerFacts:
    """What the gate found out about one signature, before the transaction."""
    signature_ok: bool = False
    approver_id: str | None = None
    not_initiator: bool = False
    role_live: bool = False
    within_limit: bool = False


def idempotency_key(dispute_id: str, request_id: str) -> str:
    """One key per request. v4 built it from dispute, invoice and amount, so two honest equal refunds became one."""
    return hashlib.sha256(f"{dispute_id}:{request_id}".encode("utf-8")).hexdigest()[:32]


def _lock_int64(key: str) -> int:
    return struct.unpack(">q", hashlib.sha256(key.encode("utf-8")).digest()[:8])[0]


def _buckets(agent_id: str, user_id: str) -> list[tuple[str, float]]:
    return sorted([(f"agent:{agent_id}", AGENT_BUCKET_CAP_CENTS), (f"user:{user_id}", USER_BUCKET_CAP_CENTS)])


async def live_permissions(fga: OpenFgaGuard, *, user_id: str, agent_id: str, policy_id: str,
                           evidence_doc_ids: list[str]) -> LivePermissions:
    user_ok = await fga.check_single(f"user:{user_id}", "initiator", f"refund_policy:{policy_id}")
    agent_ok = await fga.check_single(f"agent:{agent_id}", "executor", f"refund_policy:{policy_id}")
    evidence_ok = True
    if evidence_doc_ids:
        evidence_ok = set(evidence_doc_ids).issubset(
            await fga.filter_authorized_doc_ids(user_id, agent_id, evidence_doc_ids))
    return LivePermissions(user_ok, agent_ok, evidence_ok)


async def _peek_bucket_available(conn, scope_key: str, capacity: float) -> float:
    cur = await conn.execute(
        "SELECT tokens_cents, last_refill_epoch, EXTRACT(EPOCH FROM clock_timestamp()) "
        "FROM agent.velocity_buckets WHERE scope_key = %s",
        (scope_key,),
    )
    row = await cur.fetchone()
    if not row:
        return capacity
    tokens, last_ts, now_ts = float(row[0]), float(row[1]), float(row[2])
    return min(capacity, tokens + max(0.0, now_ts - last_ts) * capacity / BUCKET_REFILL_WINDOW_S)


async def _debit_autonomous_buckets(conn, agent_id: str, user_id: str, amount_cents: int) -> bool:
    """Sorted O(1) Postgres-clock token bucket debit (autonomous sub-cap traffic ONLY)."""
    for scope_key, cap in _buckets(agent_id, user_id):
        if amount_cents > cap:
            return False
        cur = await conn.execute(DEBIT_BUCKET_SQL, {
            "scope_key": scope_key, "capacity": cap, "cost": float(amount_cents), "rate": cap / BUCKET_REFILL_WINDOW_S,
        })
        if not await cur.fetchone():
            return False
    return True


async def credit_autonomous_buckets(conn, agent_id: str, user_id: str, amount_cents: int) -> None:
    """Gives the budget back for a refund the billing service refused for good: no money moved."""
    for scope_key, cap in _buckets(agent_id, user_id):
        await conn.execute(CREDIT_BUCKET_SQL, {"scope_key": scope_key, "capacity": cap, "amount": float(amount_cents)})


async def _invoice_left(conn, dispute_id: str, invoice_id: str) -> tuple[bool, int, str]:
    """(open, cents left, customer). Open means: it exists, it belongs to this dispute, and its status is OPEN.

    What is left comes from the ledger: every hold and payment on the invoice, through every channel, counts
    (a refund waiting for a person, an automatic pre-dispute refund, a lost chargeback)."""
    cur = await conn.execute(
        "SELECT dispute_id, paid_cents, dispute_status, customer_ref FROM agent.invoices WHERE invoice_id = %s",
        (invoice_id,))
    inv = await cur.fetchone()
    if not inv or inv[0] != dispute_id or inv[2] != "OPEN":
        return False, 0, inv[3] if inv else "cust-unknown"
    return True, max(0, int(inv[1]) - await ledger.used_on_invoice(conn, invoice_id)), inv[3]


async def _open_bank_dispute(conn, invoice_id: str) -> bool:
    row = await (await conn.execute("SELECT 1 FROM agent.bank_disputes WHERE invoice_id = %s AND state = 'OPEN'",
                                    (invoice_id,))).fetchone()
    return row is not None


async def written_amounts(conn, ticket_id: str | None) -> list[int] | None:
    """The amounts the customer wrote, or None when the refund did not come from a ticket. A forgotten
    customer's ticket can no longer be read, so nothing counts as written and a person must decide."""
    if ticket_id is None:
        return None
    try:
        return money_amounts_in_order(await ticket_text_in(conn, ticket_id))
    except (LookupError, CustomerForgotten):
        return []


async def amount_written_in_ticket(conn, ticket_id: str | None, amount_cents: int) -> bool:
    amounts = await written_amounts(conn, ticket_id)
    return amounts is None or amount_cents in amounts


async def _signer_facts(pool, fga: OpenFgaGuard, approval_id: str | None, *, user_id: str, policy_id: str,
                        dispute_id: str, invoice_id: str, request_id: str, amount_cents: int) -> SignerFacts:
    if not approval_id:
        return SignerFacts()
    async with pool.connection() as conn:
        match = await approval_matches(conn, approval_id, dispute_id=dispute_id, invoice_id=invoice_id,
                                       request_id=request_id, amount_cents=amount_cents)
    if match is None:
        return SignerFacts()
    approver, named_initiator = match
    return SignerFacts(
        signature_ok=named_initiator == user_id,  # the approval must name the person who really started it
        approver_id=approver,
        not_initiator=approver != user_id,
        role_live=await approver_may_approve(fga, approver, 0, policy_id),
        within_limit=await approver_may_approve(fga, approver, amount_cents, policy_id),
    )


def _bulk_message(row: tuple) -> bytes:
    mandate_id, incident_id, invoice_ids, amount, approver_id, expires = row
    return json.dumps(["aegis-bulk-v1", mandate_id, incident_id, sorted(invoice_ids), int(amount), approver_id,
                       int(expires)], separators=(",", ":")).encode()


async def _bulk_facts(pool, fga: OpenFgaGuard, mandate_id: str, *, user_id: str, policy_id: str, invoice_id: str,
                      amount_cents: int) -> SignerFacts:
    """A manager's one signature for many refunds in one incident (idea 28)."""
    async with pool.connection() as conn:
        row = await (await conn.execute(
            "SELECT m.mandate_id, m.incident_id, m.invoice_ids, m.amount_cents, m.approver_id, m.expires_epoch, "
            "m.signature_hex, k.public_key_hex, k.key_type, EXTRACT(EPOCH FROM now())::bigint "
            "FROM agent.bulk_mandates m JOIN agent.approver_keys k USING (approver_id) "
            "WHERE m.mandate_id = %s AND k.revoked_at IS NULL", (mandate_id,))).fetchone()
    if row is None or row[8] != "ed25519" or invoice_id not in row[2] or int(row[3]) != amount_cents:
        return SignerFacts()
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(row[7])).verify(bytes.fromhex(row[6]), _bulk_message(row[:6]))
    except (InvalidSignature, ValueError):
        return SignerFacts()
    total = int(row[3]) * len(row[2])
    return SignerFacts(signature_ok=int(row[9]) < int(row[5]), approver_id=row[4], not_initiator=row[4] != user_id,
                       role_live=await approver_may_approve(fga, row[4], 0, policy_id),
                       within_limit=await approver_may_approve(fga, row[4], total, policy_id))


async def evaluate_refund_preflight(
    pool: AsyncConnectionPool,
    fga: OpenFgaGuard,
    *,
    user_id: str,
    agent_id: str,
    policy_id: str,
    dispute_id: str,
    invoice_id: str,
    amount_cents: int,
    evidence_doc_ids: list[str],
    has_approval: bool,
    ticket_id: str | None = None,
) -> PreflightResult:
    """The agent's early look: the same rule function, assuming the approvals it needs will be given."""
    live = await live_permissions(fga, user_id=user_id, agent_id=agent_id, policy_id=policy_id,
                                  evidence_doc_ids=evidence_doc_ids)
    async with pool.connection() as conn:
        invoice_open, remaining, _ = await _invoice_left(conn, dispute_id, invoice_id)
        amounts = await written_amounts(conn, ticket_id)
        released = not await brake.brake_engaged(conn, agent_id)
        no_dispute = not await _open_bank_dispute(conn, invoice_id)
        signed_cap = await signed_auto_cap(conn)  # idea 24: a stricter cap signed by a manager, if there is one
        within_budget = True
        if amount_cents <= AUTO_APPROVE_CAP_CENTS:
            within_budget = amount_cents <= min([await _peek_bucket_available(conn, key, cap)
                                                 for key, cap in _buckets(agent_id, user_id)])
    facts = CommitFacts(
        amount_cents=amount_cents, remaining_invoice_cents=remaining,
        user_is_initiator=live.user_is_initiator, agent_is_executor=live.agent_is_executor,
        evidence_all_authorized=live.evidence_all_authorized, invoice_is_open=invoice_open,
        velocity_within_budget=within_budget, has_valid_approval=True, approver_currently_authorized=True,
        amount_written_in_ticket=amounts is None or amount_cents in amounts,
        ticket_asks_more_than_bill=bool(amounts) and max(amounts) > remaining,
        brake_released=released, no_open_bank_dispute=no_dispute,
    )
    allowed, code = evaluate_commit_decision(facts)
    if not allowed:
        return PreflightResult("DENY", code)
    if needs_a_person(facts) and not has_approval:
        if not released:
            why = "brake_engaged"
        elif facts.ticket_asks_more_than_bill:
            why = "asks_more_than_bill"
        elif amount_cents > AUTO_APPROVE_CAP_CENTS:
            why = "two_people" if needs_two_people(facts) else "over_cap"
        else:
            why = "amount_not_written_in_ticket"
        return PreflightResult("REQUIRE_APPROVAL", why)
    if signed_cap is not None and amount_cents > signed_cap and not has_approval:
        return PreflightResult("REQUIRE_APPROVAL", "over_signed_cap")
    return PreflightResult("ALLOW_NOW", code)


async def _earlier_answer(conn, idem_key: str, invoice_id: str, amount_cents: int) -> str | None:
    """The outbox id if this request was enqueued before. The same request with other numbers is refused."""
    cur = await conn.execute(
        "SELECT id, invoice_id, amount_cents FROM agent.refund_outbox WHERE idempotency_key = %s", (idem_key,))
    row = await cur.fetchone()
    if row is None:
        return None
    if (row[1], int(row[2])) != (invoice_id, amount_cents):
        raise _Denied("request_reused_for_a_different_refund")
    return str(row[0])


async def enqueue_refund_with_policy_gate(
    pool: AsyncConnectionPool,
    fga: OpenFgaGuard,
    *,
    user_id: str,
    agent_id: str,
    policy_id: str,
    dispute_id: str,
    invoice_id: str,
    request_id: str,
    amount_cents: int,
    evidence_doc_ids: list[str] | None = None,
    approval_id: str | None = None,
    ticket_id: str | None = None,
    second_approval_id: str | None = None,
    bulk_mandate_id: str | None = None,
) -> tuple[str, str, bool]:
    """Returns (outbox id, idempotency key, created). Raises PolicyViolationError with the rule's reason."""
    ev_ids = list(evidence_doc_ids or [])
    live = await live_permissions(fga, user_id=user_id, agent_id=agent_id, policy_id=policy_id, evidence_doc_ids=ev_ids)
    idem_key = idempotency_key(dispute_id, request_id)
    async with pool.connection() as conn:
        amounts = await written_amounts(conn, ticket_id)
    common = dict(user_id=user_id, policy_id=policy_id, dispute_id=dispute_id, invoice_id=invoice_id,
                  request_id=request_id, amount_cents=amount_cents)
    if bulk_mandate_id:
        first = await _bulk_facts(pool, fga, bulk_mandate_id, user_id=user_id, policy_id=policy_id,
                                  invoice_id=invoice_id, amount_cents=amount_cents)
        second = SignerFacts()
    else:
        first = await _signer_facts(pool, fga, approval_id, **common)
        second = await _signer_facts(pool, fga, second_approval_id, **common)

    outbox_id = str(uuid.uuid4())
    try:
        async with pool.connection() as conn:
            async with conn.transaction():
                for lock_id in sorted({_lock_int64(f"idem:{idem_key}"), _lock_int64(f"inv:{invoice_id}")}):
                    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (lock_id,))

                earlier = await _earlier_answer(conn, idem_key, invoice_id, amount_cents)
                if earlier:
                    return earlier, idem_key, False

                invoice_open, remaining, customer_ref = await _invoice_left(conn, dispute_id, invoice_id)
                facts = CommitFacts(
                    amount_cents=amount_cents, remaining_invoice_cents=remaining,
                    user_is_initiator=live.user_is_initiator, agent_is_executor=live.agent_is_executor,
                    evidence_all_authorized=live.evidence_all_authorized, invoice_is_open=invoice_open,
                    velocity_within_budget=True, has_valid_approval=False, approver_currently_authorized=False,
                    amount_written_in_ticket=amounts is None or amount_cents in amounts,
                    ticket_asks_more_than_bill=bool(amounts) and max(amounts) > remaining,
                    brake_released=not await brake.brake_engaged(conn, agent_id),
                    no_open_bank_dispute=not await _open_bank_dispute(conn, invoice_id),
                    approver_is_not_initiator=first.not_initiator, approver_within_limit=first.within_limit,
                    has_valid_second_approval=False,
                )
                person = needs_a_person(facts)
                basics_ok = live.all_granted and invoice_open and 0 < amount_cents <= remaining
                used_first = used_second = False
                within_budget = True
                if basics_ok and facts.no_open_bank_dispute:
                    if person:
                        if bulk_mandate_id:
                            used_first = first.signature_ok and await _use_bulk(conn, bulk_mandate_id, invoice_id)
                        else:
                            used_first = first.signature_ok and await use_approval(conn, approval_id)
                        if needs_two_people(facts) and used_first and second.signature_ok \
                                and second.approver_id != first.approver_id and second.not_initiator \
                                and second.role_live and second.within_limit:
                            used_second = await use_approval(conn, second_approval_id)
                    else:
                        within_budget = await _debit_autonomous_buckets(conn, agent_id, user_id, amount_cents)
                facts = CommitFacts(**{**facts.__dict__, "velocity_within_budget": within_budget,
                                       "has_valid_approval": used_first,
                                       "approver_currently_authorized": first.role_live,
                                       "has_valid_second_approval": used_second})
                allowed, decision_code = evaluate_commit_decision(facts)
                if not allowed:
                    raise _Denied(decision_code)

                transfer_id = await ledger.hold(conn, invoice_id=invoice_id, customer_ref=customer_ref,
                                                amount_cents=amount_cents, ref=f"outbox:{outbox_id}")
                await conn.execute(
                    "INSERT INTO agent.refund_outbox (id, idempotency_key, request_id, dispute_id, invoice_id, "
                    "user_id, agent_id, amount_cents, approval_id, second_approval_id, bulk_mandate_id, "
                    "ledger_transfer_id, status) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'PENDING')",
                    (outbox_id, idem_key, request_id, dispute_id, invoice_id, user_id, agent_id, amount_cents,
                     approval_id if person and not bulk_mandate_id else None,
                     second_approval_id if used_second else None, bulk_mandate_id if person else None, transfer_id),
                )
                tripped = (not person) and await brake.trip_if_needed(conn, agent_id)
                await append_audit_in_tx(conn, dispute_id, "OUTBOX_ENQUEUED", {
                    "outbox_id": outbox_id,
                    "idempotency_key": idem_key,
                    "request_id": request_id,
                    "invoice_id": invoice_id,
                    "amount_cents": amount_cents,
                    "decision_code": decision_code,
                    "evidence_doc_ids": ev_ids,
                    "approval_id": approval_id if person else None,
                    "second_approval_id": second_approval_id if used_second else None,
                    "bulk_mandate_id": bulk_mandate_id if person else None,
                    "ledger_transfer_id": transfer_id,
                })
                if tripped:
                    await append_audit_in_tx(conn, "brakes", "BRAKE_ENGAGED", {"scope": f"agent:{agent_id}",
                                                                              "after_outbox_id": outbox_id})
    except _Denied as denied:
        await append_audit_standalone(pool, dispute_id, "POLICY_DENIED", {
            "request_id": request_id,
            "invoice_id": invoice_id,
            "amount_cents": amount_cents,
            "reason": denied.code,
        })
        raise PolicyViolationError(denied.code) from None

    return outbox_id, idem_key, True


async def _use_bulk(conn, mandate_id: str, invoice_id: str) -> bool:
    cur = await conn.execute("INSERT INTO agent.bulk_mandate_uses (mandate_id, invoice_id) VALUES (%s, %s) "
                             "ON CONFLICT DO NOTHING RETURNING mandate_id", (mandate_id, invoice_id))
    return await cur.fetchone() is not None
