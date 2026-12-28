"""A double-entry ledger with holds, in the style of TigerBeetle's pending transfers (idea 8).

Every refund first places a hold on the invoice's account (PENDING). When the bank pays, the hold is POSTED;
when the bank refuses for good, it is VOIDED; a refund the bank pays and later takes back becomes REVERSED.
Refunds the bank makes through other channels (an automatic pre-dispute refund, a lost chargeback) are POSTED
straight away. A database trigger refuses any change that would make holds plus payments on an invoice exceed
what was paid, whatever the app's code does, so the bill is a hard ceiling across every channel.
"""
from __future__ import annotations

import uuid


def invoice_account(invoice_id: str) -> str:
    return f"invoice:{invoice_id}"


async def ensure_invoice_account(conn, invoice_id: str) -> None:
    await conn.execute(
        "INSERT INTO agent.ledger_accounts (account_id, limit_cents) SELECT %s, paid_cents FROM agent.invoices "
        "WHERE invoice_id = %s ON CONFLICT (account_id) DO NOTHING", (invoice_account(invoice_id), invoice_id))


async def used_on_invoice(conn, invoice_id: str) -> int:
    """Money held or paid back on this invoice, through every channel."""
    row = await (await conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0) FROM agent.ledger_transfers "
        "WHERE debit_account = %s AND state IN ('PENDING', 'POSTED')", (invoice_account(invoice_id),))).fetchone()
    return int(row[0])


async def hold(conn, *, invoice_id: str, customer_ref: str, amount_cents: int, ref: str, source: str = "agent") -> str:
    await ensure_invoice_account(conn, invoice_id)
    transfer_id = str(uuid.uuid4())
    await conn.execute(
        "INSERT INTO agent.ledger_transfers (transfer_id, debit_account, credit_account, amount_cents, state, source, "
        "ref) VALUES (%s, %s, %s, %s, 'PENDING', %s, %s)",
        (transfer_id, invoice_account(invoice_id), f"customer:{customer_ref}", amount_cents, source, ref))
    return transfer_id


async def posted_by_bank(conn, *, invoice_id: str, customer_ref: str, amount_cents: int, ref: str, source: str) -> bool:
    """Money the bank gave back by itself. False if this bank record was already booked."""
    await ensure_invoice_account(conn, invoice_id)
    cur = await conn.execute(
        "INSERT INTO agent.ledger_transfers (transfer_id, debit_account, credit_account, amount_cents, state, source, "
        "ref, resolved_at) VALUES (%s, %s, %s, %s, 'POSTED', %s, %s, now()) ON CONFLICT (ref) DO NOTHING "
        "RETURNING transfer_id",
        (str(uuid.uuid4()), invoice_account(invoice_id), f"customer:{customer_ref}", amount_cents, source, ref))
    return await cur.fetchone() is not None


async def _move(conn, transfer_id: str | None, frm: str, to: str) -> bool:
    if transfer_id is None:
        return False
    cur = await conn.execute(
        "UPDATE agent.ledger_transfers SET state = %s, resolved_at = now() WHERE transfer_id = %s AND state = %s "
        "RETURNING transfer_id", (to, transfer_id, frm))
    return await cur.fetchone() is not None


async def post(conn, transfer_id: str | None) -> bool:
    return await _move(conn, transfer_id, "PENDING", "POSTED")


async def void(conn, transfer_id: str | None) -> bool:
    return await _move(conn, transfer_id, "PENDING", "VOIDED")


async def reverse(conn, transfer_id: str | None) -> bool:
    """A paid refund came back. A hold that never posted is voided instead."""
    return await _move(conn, transfer_id, "POSTED", "REVERSED") or await void(conn, transfer_id)
