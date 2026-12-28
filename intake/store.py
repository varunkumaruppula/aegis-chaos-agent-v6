"""Intake: what happens to a customer's words before anything else sees them.

1. Card numbers are replaced by "[card ending 1111]", and expiry dates and security codes removed (idea 5),
   so a card number is never stored, never logged and never shown to the AI.
2. The text is encrypted with this customer's own key (idea 31), so forgetting the customer later makes it
   unreadable everywhere at once.
3. The AI gets its own view: also without people's names (idea 29), so a name cannot sway it.
"""
from __future__ import annotations

from psycopg_pool import AsyncConnectionPool

from intake.names import strip_names
from intake.redact import redact
from trust.shred import decrypt_for, encrypt_for


async def store_ticket(pool: AsyncConnectionPool, ticket_id: str, text: str, *, customer_ref: str = "cust-unknown",
                       channel: str = "customer") -> int:
    """Stores a ticket. Returns how many card numbers were removed (expiry dates and codes are removed too)."""
    clean, findings = redact(text)
    async with pool.connection() as conn:
        async with conn.transaction():
            enc, nonce = await encrypt_for(conn, customer_ref, clean, context=f"ticket:{ticket_id}")
            await conn.execute(
                "INSERT INTO agent.tickets (ticket_id, customer_ref, text_enc_hex, nonce_hex, channel) "
                "VALUES (%s, %s, %s, %s, %s)", (ticket_id, customer_ref, enc, nonce, channel))
    return sum(1 for f in findings if f.kind == "card_number")


async def ticket_text_in(conn, ticket_id: str) -> str:
    row = await (await conn.execute("SELECT customer_ref, text_enc_hex, nonce_hex FROM agent.tickets "
                                    "WHERE ticket_id = %s", (ticket_id,))).fetchone()
    if row is None:
        raise LookupError(f"No ticket {ticket_id}")
    return await decrypt_for(conn, row[0], row[1], row[2], context=f"ticket:{ticket_id}")


async def ticket_text(pool: AsyncConnectionPool, ticket_id: str) -> str:
    async with pool.connection() as conn:
        return await ticket_text_in(conn, ticket_id)


async def ticket_customer(pool: AsyncConnectionPool, ticket_id: str) -> str:
    async with pool.connection() as conn:
        row = await (await conn.execute("SELECT customer_ref FROM agent.tickets WHERE ticket_id = %s",
                                        (ticket_id,))).fetchone()
    return row[0] if row else "cust-unknown"


def ai_view(text: str) -> str:
    """What the AI may read: the stored text (cards already removed) without people's names."""
    return strip_names(text)
