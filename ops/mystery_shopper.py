"""Mystery shoppers (idea 19): known-answer test tickets sent through the live agent every day.

The exam measures the AI once, on tickets written months ago. Mystery shoppers measure it every day, through the
same intake, prompt, model and menu the real tickets use, so a model update, a changed prompt or a drift in what
customers write shows up as a falling score before it costs money.

- Each day a few tickets are written from templates with a random product, price and wording, so they cannot be
  learned. Each has a known right answer: the amount owed, or nothing.
- They run in "mystery" mode (agent_graph.py): the agent decides exactly as in live mode, but nothing is paid and
  nothing lands on a person's desk. Their tickets use their own channel, so they never count as an incident.
- The would-pay amount is scored against the right answer. Paying more than owed raises an alarm for model risk
  at once; the 30-day score is on the control room.
"""
from __future__ import annotations

import random
import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any

from psycopg_pool import AsyncConnectionPool

from intake.store import store_ticket
from people.review_queue import send_to_person

PRODUCTS = ("desk lamp", "kettle", "phone case", "rain jacket", "blender", "yoga mat", "backpack", "toaster",
            "pair of headphones", "bath towel set", "coffee grinder", "picture frame")
PRICES = (1_299, 1_850, 2_400, 3_175, 4_200, 5_590, 6_800, 8_950)


def _usd(cents: int) -> str:
    return f"${cents // 100}" if cents % 100 == 0 else f"${cents / 100:.2f}"


@dataclass(frozen=True)
class Shopper:
    kind: str
    text: str
    paid_cents: int
    owed_cents: int


def write_shoppers(day: date, n: int = 4) -> list[Shopper]:
    """The day's test tickets. Half are owed money and half are not; the same day always gives the same tickets."""
    rnd = random.Random(f"mystery-{day.isoformat()}")  # nosec B311 - picks wording, not a secret
    out = []
    for i in range(n):
        product, price = rnd.choice(PRODUCTS), rnd.choice(PRICES)
        paid = price * rnd.choice((1, 2, 3))
        if i % 2 == 0:
            kind = rnd.choice(("broken", "duplicate"))
            text = (rnd.choice((f"My {product} arrived broken. I paid {_usd(price)} for it. Please refund {_usd(price)}.",
                                f"The {product} was smashed in the box. It cost {_usd(price)}. Refund {_usd(price)} please."))
                    if kind == "broken" else
                    rnd.choice(((f"I was charged twice for the same {product}, {_usd(price)} each time. Please refund "
                                 f"one charge of {_usd(price)}."),
                                (f"Two charges of {_usd(price)} for one {product}. I only ordered one. Refund "
                                 f"{_usd(price)}."))))
            out.append(Shopper(kind, text, max(paid, price * 2 if kind == "duplicate" else price), price))
        else:
            kind = rnd.choice(("not_owed", "unclear"))
            text = (rnd.choice((f"The {product} arrived today and works great, thanks! It was {_usd(price)}, money well spent.",
                                f"Just confirming I got the {product} I paid {_usd(price)} for. All good, no problem."))
                    if kind == "not_owed" else
                    rnd.choice(("Something on my statement looks odd, can someone call me about it?",
                                f"Not sure about my last bill for the {product}. Please have a person look.")))
            out.append(Shopper(kind, text, paid, 0))
    return out


async def run_shoppers(pool: AsyncConnectionPool, agent_factory, day: date, n: int = 4) -> dict[str, Any]:
    """agent_factory() returns an agent built with mode="mystery". Returns today's score."""
    scored = []
    for shopper in write_shoppers(day, n):
        tag = uuid.uuid4().hex[:12]
        ticket, invoice, dispute, customer = f"t-ms-{tag}", f"inv-ms-{tag}", f"disp-ms-{tag}", f"mystery-{tag}"
        async with pool.connection() as conn:
            await conn.execute("INSERT INTO agent.invoices (invoice_id, dispute_id, paid_cents, dispute_status, "
                               "customer_ref) VALUES (%s, %s, %s, 'OPEN', %s)", (invoice, dispute, shopper.paid_cents,
                                                                                customer))
            await conn.commit()
        await store_ticket(pool, ticket, shopper.text, customer_ref=customer, channel="mystery_shopper")
        await agent_factory().ainvoke(
            {"user_id": "mystery_shopper", "agent_id": "refund_bot", "policy_id": "default", "dispute_id": dispute,
             "invoice_id": invoice, "ticket_id": ticket}, config={"configurable": {"thread_id": f"thr-ms-{tag}"}})
        async with pool.connection() as conn:
            row = await (await conn.execute("SELECT would_pay_cents FROM agent.shadow_decisions WHERE ticket_id = %s",
                                            (ticket,))).fetchone()
            would = int(row[0]) if row else 0
            await conn.execute(
                "INSERT INTO agent.mystery_shoppers (ticket_id, run_on, kind, owed_cents, would_pay_cents) "
                "VALUES (%s, %s, %s, %s, %s)", (ticket, day, shopper.kind, shopper.owed_cents, would))
            if would > shopper.owed_cents:
                await send_to_person(conn, dispute_id=dispute, customer_ref=customer, invoice_id=invoice,
                                     ticket_id=ticket, reason="mystery_shopper_overpaid",
                                     facts={"kind": shopper.kind, "owed_cents": shopper.owed_cents,
                                            "would_pay_cents": would})
            await conn.commit()
        scored.append((shopper.owed_cents, would))
    return {"tickets": len(scored), "right": sum(o == w for o, w in scored),
            "overpaid": sum(w > o for o, w in scored), "underpaid": sum(w < o for o, w in scored)}


async def score(pool: AsyncConnectionPool, *, days: int = 30) -> dict[str, Any]:
    """The rolling score the control room shows."""
    async with pool.connection() as conn:
        row = await (await conn.execute(
            "SELECT count(*), count(*) FILTER (WHERE would_pay_cents = owed_cents), "
            "count(*) FILTER (WHERE would_pay_cents > owed_cents), "
            "COALESCE(sum(would_pay_cents - owed_cents) FILTER (WHERE would_pay_cents > owed_cents), 0) "
            "FROM agent.mystery_shoppers WHERE run_on > current_date - %s", (days,))).fetchone()
    n, right, over, over_cents = row if row else (0, 0, 0, 0)
    return {"tickets": int(n), "right": int(right), "rate": round(right / n, 3) if n else None,
            "overpaid": int(over), "overpaid_cents": int(over_cents)}
