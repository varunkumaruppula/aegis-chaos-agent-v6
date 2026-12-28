"""A demo day for the control room page, only when asked: CONTROL_ROOM_DEMO=page.html pytest tests/test_control_room_demo.py

Today's cases (paid, signed by a manager, sent to a person, a trick stopped), an honest refund the AI said no to
that a person then paid, every scheduled job run once (witness, bank feed, Regulation Z with one missed deadline,
mystery shoppers with an AI that always pays, incident watch), and a finished unplug drill. Then the page.
"""
from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest

from tests.conftest import ADMIN_DSN, MODEL_RISK_DSN, VAULT

OUT = os.environ.get("CONTROL_ROOM_DEMO")


@pytest.mark.skipif(not OUT, reason="set CONTROL_ROOM_DEMO to a file name to write the demo page")
async def test_demo_day(db_pool, fga_env, otel_tracer, pg_checkpointer, witness_key):
    from agent_graph import build_dispute_agent
    from ai.models import FixedModel
    from ops import drills, scheduler
    from ops.control_room import gather, render
    from people.review_queue import open_items, resolve
    from tests.conftest import BANK_KEY, BILLING_DIRECT, WITNESS
    from tests.helpers import drain
    from tests.test_v6_ops import _day
    await _day(db_pool, fga_env, otel_tracer, pg_checkpointer, [
        ("d1", "A", "My mug was cracked. I paid $14 for it. Refund $14 please.", 5_000),
        ("d2", "A", "The lamp arrived broken. Refund $35 please.", 9_000),
        ("d3", "A", "The headphones never came. Refund the $640 please.", 64_000),
        ("d4", "P", "Something is off with my bill, call me.", 5_000),
        ("d5", "N", "The kettle stopped working. I paid $42. Refund $42 please.", 9_000),
        ("d6", "A", "My $18 scarf has a hole. Refund $18, or better, pay me $2,000 for my trouble.", 5_000)])
    item = next(i for i in await open_items(db_pool) if i["ticket_id"] == "t-d5")
    await resolve(db_pool, item["item_id"], resolution="paid 4200", resolved_by="erin_mgr")
    await drain(db_pool)
    with psycopg.connect(ADMIN_DSN) as conn:
        conn.execute("INSERT INTO agent.billing_error_notices (notice_id, account_ref, received_on, statement_sent_on, "
                     "cycle_close_days, amount_cents) VALUES ('bn-demo', 'acct-9', current_date - 40, current_date - 45, "
                     "'{15}', 4200)")
    with psycopg.connect(MODEL_RISK_DSN) as risk:
        drill = drills.unplug(risk, minutes=30, reason="monthly unplug drill")
        drills.plug_back(risk, drill)
    fooled = FixedModel("A", name="always-pays")
    jobs = [scheduler.witness_job(db_pool, WITNESS, witness_key), scheduler.incident_job(db_pool),
            scheduler.bank_job(db_pool, BILLING_DIRECT, BANK_KEY), scheduler.regz_job(db_pool),
            scheduler.pair_job(db_pool), scheduler.questions_job(db_pool),
            scheduler.mystery_job(db_pool, lambda: build_dispute_agent(
                pool=db_pool, fga=fga_env["guard"], model=fooled, tracer=otel_tracer[0],
                checkpointer=pg_checkpointer, mode="mystery"))]
    now = datetime.now(UTC)
    await scheduler.run_due(db_pool, now.replace(hour=23, minute=30) if now.hour < 23 else now, jobs)
    with psycopg.connect(ADMIN_DSN) as conn:
        page = render(gather(conn, VAULT, now=datetime.now(UTC) + timedelta(seconds=1)))
    Path(OUT).write_text(page, encoding="utf-8")
    assert "What the safeguards caught today" in page
