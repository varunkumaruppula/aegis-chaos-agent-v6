"""Regulation Z billing-error clocks (idea 11), for the card-company version of this agent.

From 12 CFR 1026.13 (CFPB text):
- (b) the customer's notice must arrive no later than 60 days after the creditor sent the first statement that
  shows the error;
- (c)(1) the creditor acknowledges in writing within 30 days of receiving it, unless it resolves it sooner;
- (c)(2) the creditor resolves it within two complete billing cycles, and in no case later than 90 days after
  receiving it; the official commentary says two complete cycles means two actual cycles after receipt;
- (d)(1) meanwhile the creditor may not try to collect the disputed amount.
This is a calculator and a checker, not legal advice: a compliance team must confirm how it is used.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, timedelta


@dataclass(frozen=True)
class Clocks:
    notice_in_time: bool
    acknowledge_by: date
    resolve_by: date
    may_collect_disputed_amount: bool


def resolve_deadline(received_on: date, cycle_close_dates: list[date]) -> date:
    """The end of the second complete billing cycle after receipt, but never later than 90 days."""
    closes = sorted(d for d in cycle_close_dates if d >= received_on)
    starts_a_cycle = (received_on - timedelta(days=1)) in cycle_close_dates  # received on a cycle's first day
    needed = 1 if starts_a_cycle else 2
    if len(closes) <= needed:
        raise ValueError("give the billing cycle close dates for at least the next three cycles")
    return min(closes[needed], received_on + timedelta(days=90))


def clocks(*, received_on: date, first_statement_sent_on: date, cycle_close_dates: list[date],
           resolved_on: date | None = None) -> Clocks:
    return Clocks(
        notice_in_time=received_on <= first_statement_sent_on + timedelta(days=60),
        acknowledge_by=received_on + timedelta(days=30),
        resolve_by=resolve_deadline(received_on, cycle_close_dates),
        may_collect_disputed_amount=resolved_on is not None,
    )


def overdue(today: date, received_on: date, cycle_close_dates: list[date], *, acknowledged_on: date | None,
            resolved_on: date | None) -> list[str]:
    """What is late today, in plain words."""
    c = clocks(received_on=received_on, first_statement_sent_on=received_on, cycle_close_dates=cycle_close_dates,
               resolved_on=resolved_on)
    late = []
    if acknowledged_on is None and resolved_on is None and today > c.acknowledge_by:
        late.append(f"acknowledgment was due {c.acknowledge_by.isoformat()}")
    if resolved_on is None and today > c.resolve_by:
        late.append(f"resolution was due {c.resolve_by.isoformat()}")
    return late


# ---- Alarms (run daily by ops/scheduler.py) ----------------------------------------------------------------------

ACK_WARN_DAYS = 5      # say so this many days before the acknowledgment is due
RESOLVE_WARN_DAYS = 10  # and this many days before the resolution is due


def cycle_closes(received_on: date, close_days: list[int], months: int = 5) -> list[date]:
    """The account's cycle close dates from the month the notice arrived, for `months` months. close_days are days
    of the month (31 means the month's last day in shorter months)."""
    out = []
    y, m = received_on.year, received_on.month
    for _ in range(months):
        last = calendar.monthrange(y, m)[1]
        out += [date(y, m, min(d, last)) for d in close_days]
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return sorted(set(out))


def alarms_for(today: date, *, received_on: date, statement_sent_on: date, close_days: list[int],
               acknowledged_on: date | None, resolved_on: date | None) -> list[tuple[str, date]]:
    """(kind, due date) for one notice. Nothing for a notice that came too late for Regulation Z to apply."""
    if resolved_on is not None or received_on > statement_sent_on + timedelta(days=60):
        return []
    c = clocks(received_on=received_on, first_statement_sent_on=statement_sent_on,
               cycle_close_dates=cycle_closes(received_on, close_days))
    out = []
    if acknowledged_on is None:
        if today > c.acknowledge_by:
            out.append(("acknowledge_late", c.acknowledge_by))
        elif today >= c.acknowledge_by - timedelta(days=ACK_WARN_DAYS):
            out.append(("acknowledge_soon", c.acknowledge_by))
    if today > c.resolve_by:
        out.append(("resolve_late", c.resolve_by))
    elif today >= c.resolve_by - timedelta(days=RESOLVE_WARN_DAYS):
        out.append(("resolve_soon", c.resolve_by))
    return out


async def raise_alarms(pool, today: date) -> dict[str, int]:
    """Checks every open billing-error notice. Each alarm is raised once; a late one also goes to a person."""
    from people.review_queue import send_to_person
    counts = {"acknowledge_soon": 0, "acknowledge_late": 0, "resolve_soon": 0, "resolve_late": 0}
    async with pool.connection() as conn:
        rows = await (await conn.execute(
            "SELECT notice_id, account_ref, received_on, statement_sent_on, cycle_close_days, acknowledged_on, "
            "resolved_on, amount_cents FROM agent.billing_error_notices WHERE resolved_on IS NULL")).fetchall()
        for notice, account, received, sent, close_days, acked, resolved, amount in rows:
            for kind, due in alarms_for(today, received_on=received, statement_sent_on=sent, close_days=list(close_days),
                                        acknowledged_on=acked, resolved_on=resolved):
                new = await (await conn.execute(
                    "INSERT INTO agent.regz_alarms (notice_id, kind, due_on, raised_on) VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT DO NOTHING RETURNING notice_id", (notice, kind, due, today))).fetchone()
                if new is None:
                    continue
                counts[kind] += 1
                if kind.endswith("_late"):
                    await send_to_person(conn, dispute_id=notice, customer_ref=account, reason=f"regz_late: {kind}",
                                         facts={"notice_id": notice, "due_on": due.isoformat(),
                                                "amount_cents": amount})
        await conn.commit()
    return counts
