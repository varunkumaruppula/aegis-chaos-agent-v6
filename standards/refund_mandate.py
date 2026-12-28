"""Refund mandates (ideas 22 and 37): a customer's own AI assistant asks for a refund, with proof the customer
sent it. Specification: docs/refund-mandate-spec.md.

The mandate proves who is asking, not that money is owed: it becomes a ticket like any other, and the menu,
the gate and the vault decide exactly as for a ticket the customer typed. It only adds that the request is
really from the customer (signed with a key the customer registered), for this invoice, up to this amount,
once, and before it expires.
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict, dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from psycopg_pool import AsyncConnectionPool

from ai.menu import dollars
from intake.store import store_ticket

MANDATE_TYPE = "aegis.refund-mandate/1"
MAX_LIFETIME_SECONDS = 7 * 24 * 3600


class MandateRejected(ValueError):
    pass


@dataclass(frozen=True)
class RefundMandate:
    mandate_id: str
    customer_ref: str
    merchant: str
    invoice_id: str
    max_refund_cents: int
    reason: str
    shopper_agent: str
    created_at: int
    expires_at: int
    type: str = MANDATE_TYPE

    def canonical(self) -> bytes:
        """Sorted keys, no spaces, UTF-8. With only strings and whole numbers this equals RFC 8785 (JCS)."""
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def new_mandate(*, customer_ref: str, invoice_id: str, max_refund_cents: int, reason: str,
                shopper_agent: str = "assistant.example", merchant: str = "aegis-demo-shop",
                ttl_seconds: int = 24 * 3600) -> RefundMandate:
    now = int(time.time())
    return RefundMandate(f"rm_{uuid.uuid4().hex[:16]}", customer_ref, merchant, invoice_id, max_refund_cents,
                         reason[:500], shopper_agent, now, now + ttl_seconds)


def sign(key: Ed25519PrivateKey, mandate: RefundMandate) -> str:
    return key.sign(mandate.canonical()).hex()


def verify_offline(mandate: RefundMandate, signature_hex: str, public_key_hex: str, *, now: int | None = None,
                   merchant: str = "aegis-demo-shop") -> None:
    """The checks that need no database. Raises MandateRejected."""
    now = int(time.time()) if now is None else now
    if mandate.type != MANDATE_TYPE:
        raise MandateRejected("unknown_mandate_type")
    if mandate.merchant != merchant:
        raise MandateRejected("mandate_for_another_merchant")
    if not mandate.created_at - 300 <= now <= mandate.expires_at:
        raise MandateRejected("mandate_expired_or_not_yet_valid")
    if mandate.expires_at - mandate.created_at > MAX_LIFETIME_SECONDS:
        raise MandateRejected("mandate_lives_too_long")
    if mandate.max_refund_cents <= 0:
        raise MandateRejected("mandate_amount_not_positive")
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key_hex)).verify(bytes.fromhex(signature_hex),
                                                                                  mandate.canonical())
    except (InvalidSignature, ValueError):
        raise MandateRejected("mandate_signature_invalid") from None


async def intake_mandate(pool: AsyncConnectionPool, mandate: RefundMandate, signature_hex: str) -> str:
    """Checks a mandate and turns it into a ticket. Returns the ticket id."""
    async with pool.connection() as conn:
        key = await (await conn.execute("SELECT public_key_hex FROM agent.customer_keys WHERE customer_ref = %s",
                                        (mandate.customer_ref,))).fetchone()
        owner = await (await conn.execute("SELECT customer_ref FROM agent.invoices WHERE invoice_id = %s",
                                          (mandate.invoice_id,))).fetchone()
    if key is None:
        raise MandateRejected("customer_has_no_registered_key")
    verify_offline(mandate, signature_hex, key[0])
    if owner is None or owner[0] != mandate.customer_ref:
        raise MandateRejected("invoice_is_not_this_customers")
    async with pool.connection() as conn:
        used = await (await conn.execute("INSERT INTO agent.mandates_used (mandate_id) VALUES (%s) ON CONFLICT "
                                         "DO NOTHING RETURNING mandate_id", (mandate.mandate_id,))).fetchone()
        await conn.commit()
    if used is None:
        raise MandateRejected("mandate_already_used")
    ticket_id = f"tkt-{mandate.mandate_id}"
    text = (f"Refund request sent by the customer's assistant ({mandate.shopper_agent}) for invoice "
            f"{mandate.invoice_id}. Reason given: {mandate.reason} Amount asked: {dollars(mandate.max_refund_cents)}")
    await store_ticket(pool, ticket_id, text, customer_ref=mandate.customer_ref, channel="agent_mandate")
    return ticket_id
