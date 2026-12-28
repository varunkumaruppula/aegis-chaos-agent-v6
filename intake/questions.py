"""Asking the customer one question (ideas 2 and 20), instead of handing every unclear case to a person.

Two questions, both fixed templates: the AI never writes to a customer, so a ticket cannot make it say anything.

- which_amount: the ticket names several amounts and the AI could not tell which one is owed. The customer is
  asked to reply with one of them. Only amounts from their own ticket that fit the bill are offered, and code,
  not the AI, reads the reply: exactly one offered amount must appear in it.
- fresh_photo: the ticket's photo was used before for another claim, or edited after it was signed. The customer
  is asked for a new photo through our camera page, which signs a one-time code into the photo's Content
  Credentials (C2PA). The answer counts only if the signed record is intact, carries this question's code, arrives
  in time, and the picture is not a copy of one sent for another claim. This proves the picture was taken after we
  asked; it does not prove the damage is real, so the AI and the gate still decide as before.

Each case gets at most one question (the table's dispute_id is unique), answered once, within 30 minutes for a
photo and 3 days for a reply. Anything else goes to a person, exactly as before.
"""
from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

from psycopg_pool import AsyncConnectionPool

from ai.menu import dollars
from intake.photos import challenge_in, check_photo
from intake.store import store_ticket
from policy_spec import money_amounts_in_order

LIFETIME = {"which_amount": timedelta(days=3), "fresh_photo": timedelta(minutes=30)}


def question_text(kind: str, *, options_cents: list[int] | None = None, nonce: str | None = None) -> str:
    if kind == "which_amount":
        listed = " or ".join(dollars(c) for c in sorted(options_cents or []))
        return f"To refund the right amount, please reply with one of these amounts from your message: {listed}."
    return ("Please send a new photo of the item now, using the camera link in this message. The link adds the "
            f"code {nonce} to the photo, and it works for 30 minutes.")


async def ask(pool: AsyncConnectionPool, *, dispute_id: str, ticket_id: str, kind: str,
              options_cents: list[int] | None = None, now: datetime | None = None) -> dict | None:
    """The question for this case, created once. None if this case was already asked about another message."""
    now = now or datetime.now(UTC)
    question_id = f"q:{dispute_id}"
    nonce = "-".join(secrets.token_hex(2).upper() for _ in range(2)) if kind == "fresh_photo" else None
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO agent.customer_questions (question_id, ticket_id, dispute_id, kind, options_cents, nonce, "
            "asked_at, expires_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (dispute_id) DO NOTHING",
            (question_id, ticket_id, dispute_id, kind, options_cents, nonce, now, now + LIFETIME[kind]))
        row = await (await conn.execute("SELECT ticket_id, kind, options_cents, nonce, answered_at FROM "
                                        "agent.customer_questions WHERE dispute_id = %s", (dispute_id,))).fetchone()
        await conn.commit()
    if row is None:
        raise LookupError(f"no question stored for {dispute_id}")
    if row[0] != ticket_id or row[1] != kind:
        return None  # one question per case: this case already had its question
    return {"question_id": question_id, "kind": kind,
            "text": question_text(kind, options_cents=row[2], nonce=row[3]), "answered": row[4] is not None}


async def answer(pool: AsyncConnectionPool, question_id: str, *, reply_text: str | None = None,
                 photo_bytes: bytes | None = None, mime: str = "image/jpeg", now: datetime | None = None) -> str:
    """Records the customer's answer and the verdict, once. Returns the verdict."""
    now = now or datetime.now(UTC)
    async with pool.connection() as conn:
        row = await (await conn.execute(
            "SELECT q.ticket_id, q.kind, q.options_cents, q.nonce, q.expires_at, q.answered_at, t.customer_ref "
            "FROM agent.customer_questions q JOIN agent.tickets t USING (ticket_id) WHERE q.question_id = %s",
            (question_id,))).fetchone()
    if row is None:
        raise LookupError(question_id)
    ticket_id, kind, options, nonce, expires_at, answered_at, customer = row
    if answered_at is not None:
        raise ValueError("this question was already answered")
    chosen, why = None, ""
    if now > expires_at:
        verdict, why = "expired", "answered too late"
    elif kind == "which_amount":
        await store_ticket(pool, f"{ticket_id}:reply", reply_text or "", customer_ref=customer)  # cards removed
        named = {a for a in money_amounts_in_order(reply_text or "") if a in (options or [])}
        verdict, chosen = ("chose_amount", named.pop()) if len(named) == 1 else ("unclear", None)
        why = "" if chosen else "the reply did not name exactly one of the amounts offered"
    else:
        challenge = challenge_in(photo_bytes or b"", mime)
        if not challenge or challenge.get("nonce") != nonce or challenge.get("question_id") != question_id:
            verdict, why = "photo_failed", "the photo does not carry this question's code in intact Content Credentials"
        else:
            check = await check_photo(pool, photo_id=f"{question_id}:photo", ticket_id=ticket_id, customer_ref=customer,
                                      image_bytes=photo_bytes or b"", mime=mime)
            verdict, why = ("photo_failed", "the new photo is a copy of one sent for another claim") \
                if check["needs_a_person"] else ("photo_ok", "")
    async with pool.connection() as conn:
        await conn.execute("UPDATE agent.customer_questions SET answered_at = %s, verdict = %s, chosen_cents = %s, "
                           "why = %s WHERE question_id = %s AND answered_at IS NULL",
                           (now, verdict, chosen, why, question_id))
        await conn.commit()
    return verdict


async def verdict_of(pool: AsyncConnectionPool, question_id: str) -> tuple[str | None, int | None]:
    async with pool.connection() as conn:
        row = await (await conn.execute("SELECT verdict, chosen_cents FROM agent.customer_questions WHERE question_id = %s",
                                        (question_id,))).fetchone()
    return (row[0], row[1]) if row else (None, None)
