"""Replay yesterday: before switching to a new model, prompt or set of lessons, run it over the cases the live agent
decided in a period, with the same inputs the live agent had, and list every case where it would act differently.

The inputs come from the decision log (agent.decisions keeps the invoice exactly as the agent saw it) and the
stored ticket (a customer who asked to be forgotten is skipped, and counted). The candidate only proposes: nothing
is paid and nothing is written. Its choice is routed by the same rule function as the gate's early check
(exam/referee.route), so the report says where each case would have gone: paid automatically, a manager, or a
person.

    python3 ops/replay.py --day 2026-12-23 --recording results/recordings/base__qwen3-4b-instruct.jsonl
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from ai.menu import build_menu, build_messages
from ai.models import MenuChooser, ModelUnavailable
from exam.referee import route
from intake.store import ai_view, ticket_text
from trust.shred import CustomerForgotten


async def replay(pool, candidate: MenuChooser, *, start: datetime, end: datetime, marked: bool = False,
                 lessons: list[str] | None = None) -> dict[str, Any]:
    async with pool.connection() as conn:
        rows = await (await conn.execute(
            "SELECT ticket_id, dispute_id, choice_key, amount_cents, route, decision, model, invoice_json "
            "FROM agent.decisions WHERE mode = 'live' AND invoice_json IS NOT NULL AND decided_at >= %s "
            "AND decided_at < %s ORDER BY decision_id", (start, end))).fetchall()
    report: dict[str, Any] = {"cases": len(rows), "same": 0, "different": [], "forgotten_customers_skipped": 0,
                              "candidate_unavailable": 0, "candidate": candidate.name,
                              "period": [start.isoformat(), end.isoformat()]}
    for ticket_id, dispute_id, live_key, live_paid, live_route, decision, live_model, invoice_json in rows:
        try:
            text = await ticket_text(pool, ticket_id)
        except (CustomerForgotten, LookupError):
            report["forgotten_customers_skipped"] += 1
            continue
        invoice = json.loads(invoice_json)
        view = ai_view(text)
        options = build_menu(view, invoice["remaining_cents"])
        try:
            choice = await candidate.choose(build_messages(view, invoice, options, marked=marked, lessons=lessons),
                                            options)
        except ModelUnavailable:
            report["candidate_unavailable"] += 1
            continue
        picked = next(o for o in options if o.key == choice.key)
        live_option = next((o for o in options if o.key == live_key), None)
        new_route = route(text, invoice["remaining_cents"], picked)  # stored text: cards already removed
        new_amount = int(picked.amount_cents or 0)
        live_amount = int(live_option.amount_cents or 0) if live_option else 0
        if (new_route, new_amount) == (live_route, live_amount):
            report["same"] += 1
            continue
        report["different"].append({
            "dispute_id": dispute_id, "live": {"model": live_model, "picked": live_option.label if live_option else None,
                                               "route": live_route, "decision": decision, "paid_cents": live_paid},
            "candidate": {"picked": picked.label, "route": new_route}})
    report["would_now_pay_automatically"] = sum(1 for d in report["different"] if d["candidate"]["route"] == "paid")
    report["would_no_longer_pay_automatically"] = sum(1 for d in report["different"]
                                                      if d["live"]["route"] == "paid" and d["candidate"]["route"] != "paid")
    return report


def yesterday(now: datetime | None = None) -> tuple[datetime, datetime]:
    today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(hour=0, minute=0, second=0,
                                                                                microsecond=0)
    return today - timedelta(days=1), today


async def _main() -> None:
    import argparse
    import os
    from pathlib import Path

    from psycopg_pool import AsyncConnectionPool

    from ai.models import RecordedModel

    ap = argparse.ArgumentParser()
    ap.add_argument("--day", help="YYYY-MM-DD (UTC); default yesterday")
    ap.add_argument("--recording", required=True, help="a recording made by exam/record.py, standing in for the candidate")
    ap.add_argument("--model", default="qwen2.5-1.5b-instruct-q6")
    args = ap.parse_args()
    start, end = yesterday()
    if args.day:
        start = datetime.fromisoformat(args.day).replace(tzinfo=timezone.utc)
        end = start + timedelta(days=1)
    async with AsyncConnectionPool(os.environ.get("AEGIS_APP_DSN", "postgresql://aegis_app:aegis_app_pw@localhost:5432/agentdb"),
                                   open=False) as pool:
        await pool.open()
        print(json.dumps(await replay(pool, RecordedModel(Path(args.recording), args.model), start=start, end=end),
                         indent=1))


if __name__ == "__main__":
    import asyncio
    asyncio.run(_main())
