"""The flood guard: a burst of tickets waits for a person instead of being paid automatically.

Two simple tripwires. One customer sending more than 5 tickets in a day is held (someone may be farming small
refunds). More than 200 tickets from everyone in 10 minutes means a flood or an incident; new tickets wait, and
incident clustering (money/incidents.py) lets a manager handle a real incident with one bulk mandate.
Tickets without a known customer cannot be counted per customer; only the global tripwire applies to them.
"""
from __future__ import annotations

from psycopg_pool import AsyncConnectionPool

PER_CUSTOMER_PER_DAY = 5
GLOBAL_PER_TEN_MINUTES = 200


async def check(pool: AsyncConnectionPool, customer_ref: str) -> str | None:
    """None if the ticket may go on; otherwise why it is held."""
    async with pool.connection() as conn:
        everyone = (await (await conn.execute(
            "SELECT count(*) FROM agent.tickets WHERE received_at > now() - interval '10 minutes'")).fetchone())[0]
        mine = 0
        if customer_ref != "cust-unknown":
            mine = (await (await conn.execute(
                "SELECT count(*) FROM agent.tickets WHERE customer_ref = %s AND received_at > now() - interval '1 day'",
                (customer_ref,))).fetchone())[0]
    if mine > PER_CUSTOMER_PER_DAY:
        return f"{mine} tickets from one customer in a day"
    if everyone > GLOBAL_PER_TEN_MINUTES:
        return f"{everyone} tickets in 10 minutes"
    return None
