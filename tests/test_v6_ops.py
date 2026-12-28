"""Stage 5 of v6: what a bank's risk, compliance and operations teams need around the agent."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import psycopg
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from mcp import Client

from money.stripe_adapter import STATUS, WebhookRejected, refund_request, sign_for_tests, to_bank_event, verify_webhook
from ops import process_mining, regz, rules_en, staffing
from ops.mcp_gate import build_mcp_gate
from ops.model_files import checked
from ops.signed_models import ModelNotTrusted, sign, verify
from people import oversight
from tests.conftest import ADMIN_DSN, seed_invoice
from tests.helpers import refund

ROOT = Path(__file__).resolve().parents[1]


# 56. IDEA 11: REGULATION Z CLOCKS
def test_56_regulation_z_clocks():
    closes = [date(2027, m, 15) for m in range(1, 13)]  # statements close on the 15th of each month
    c = regz.clocks(received_on=date(2027, 3, 20), first_statement_sent_on=date(2027, 2, 15), cycle_close_dates=closes)
    assert c.notice_in_time and c.acknowledge_by == date(2027, 4, 19)
    assert c.resolve_by == date(2027, 6, 15)  # Mar 16-Apr 15 is not complete; Apr 16-May 15 and May 16-Jun 15 are
    assert not c.may_collect_disputed_amount
    on_cycle_start = regz.resolve_deadline(date(2027, 3, 16), closes)
    assert on_cycle_start == date(2027, 4, 15) + timedelta(days=30)  # received on a cycle's first day: it counts
    long_cycles = [date(2027, 1, 31), date(2027, 3, 31), date(2027, 5, 31), date(2027, 7, 31)]
    assert regz.resolve_deadline(date(2027, 2, 1), long_cycles) == date(2027, 2, 1) + timedelta(days=90)  # 90-day cap
    late = regz.clocks(received_on=date(2027, 4, 20), first_statement_sent_on=date(2027, 2, 15), cycle_close_dates=closes)
    assert not late.notice_in_time  # 64 days after the statement
    assert regz.overdue(date(2027, 4, 25), date(2027, 3, 20), closes, acknowledged_on=None, resolved_on=None) == [
        "acknowledgment was due 2027-04-19"]
    # The alarms the daily job raises (ops/scheduler.py): near, missed, and none for a notice Reg Z does not cover.
    notice = {"received_on": date(2027, 3, 20), "statement_sent_on": date(2027, 2, 15), "close_days": [15]}
    assert regz.alarms_for(date(2027, 4, 15), **notice, acknowledged_on=None, resolved_on=None) == [
        ("acknowledge_soon", date(2027, 4, 19))]
    assert regz.alarms_for(date(2027, 6, 6), **notice, acknowledged_on=date(2027, 3, 25), resolved_on=None) == [
        ("resolve_soon", date(2027, 6, 15))]
    assert regz.alarms_for(date(2027, 6, 16), **notice, acknowledged_on=date(2027, 3, 25), resolved_on=None) == [
        ("resolve_late", date(2027, 6, 15))]
    assert regz.alarms_for(date(2027, 6, 16), **notice, acknowledged_on=None, resolved_on=date(2027, 5, 1)) == []
    assert regz.alarms_for(date(2027, 5, 30), **{**notice, "received_on": date(2027, 4, 20)}, acknowledged_on=None,
                           resolved_on=None) == []  # 64 days after the statement: the clocks do not apply
    assert regz.cycle_closes(date(2027, 1, 20), [31])[:3] == [date(2027, 1, 31), date(2027, 2, 28), date(2027, 3, 31)]


# 57. STAFFING: HOW MANY REVIEWERS THE PERSON QUEUE NEEDS (ERLANG C)
def test_57_staffing_calculator():
    for agents, traffic in [(3, 2.0), (10, 8.5), (14, 10.0), (30, 25.3)]:
        assert staffing.erlang_c(agents, traffic) == pytest.approx(staffing.erlang_c_direct(agents, traffic), rel=1e-9)
    assert staffing.erlang_c(5, 6.0) == 1.0  # fewer reviewers than work: everyone waits
    p = staffing.plan(tickets_per_hour=300, share_to_people=0.4, minutes_each=4)  # 120 reviews an hour, 8 Erlangs
    assert p["to_people_per_hour"] == 120 and p["reviewers"] >= 9 and p["service_level"] >= 0.8
    assert staffing.service_level(p["reviewers"] - 1, 120, 4, 15) < 0.8


# 58. IDEA 24: THE PLAIN-ENGLISH RULES MATCH THE CODE, AND A CHANGE IS REPORTED BEFORE IT IS SWITCHED ON
def test_58_plain_english_rules():
    assert rules_en.check(rules_en.current_text()) is None
    dropped = rules_en.current_text().replace("Refuse unless the card's bank has no open dispute. (open_bank_dispute)\n", "")
    difference = rules_en.check(dropped)  # the first case where the English no longer matches the code, in words
    assert difference is not None and "code says (False, 'open_bank_dispute')" in difference
    with pytest.raises(ValueError, match="does not follow any rule pattern"):
        rules_en.parse("Refund whatever the customer asks.")
    report = rules_en.change_report(rules_en.current_text(), rules_en.current_text().replace("above $500.", "above $250."))
    assert (report["decisions_that_change"], report["now_allowed"], report["now_refused"]) == (32, 2, 30)


# 59. IDEA 7: THE STRIPE ADAPTER (UNIT-TESTED ONLY: NO STRIPE ACCOUNT)
def test_59_stripe_adapter():
    req = refund_request(charge_or_payment_intent="pi_123", amount_cents=4_200, idempotency_key="k1",
                         dispute_id="d1", invoice_id="i1", secret_key="sk_test_x")  # noqa: S106 - a made-up test key
    assert req["headers"]["Idempotency-Key"] == "k1" and req["form"]["payment_intent"] == "pi_123"
    assert STATUS["canceled"] == STATUS["failed"] == "failed" and STATUS["requires_action"] == "pending"
    body = json.dumps({"id": "evt_1", "type": "refund.updated", "created": 1800000000, "data": {"object": {
        "id": "re_1", "amount": 4200, "status": "failed", "failure_reason": "expired_or_canceled_card",
        "metadata": {"aegis_idempotency_key": "k1", "dispute_id": "d1", "invoice_id": "i1"}}}}).encode()
    header = sign_for_tests(body, "whsec_test", 1800000000)
    event = verify_webhook(body, header + ",v0=ignored,payload=abc", "whsec_test", now=1800000100)
    mapped = to_bank_event(event, seq=1)
    assert mapped["payload"]["state"] == "failed" and mapped["payload"]["idempotency_key"] == "k1"
    for bad_header, now in [(header, 1800000400), (header.replace("v1=", "v1=00"), 1800000100), ("t=1", 1)]:
        with pytest.raises(WebhookRejected):
            verify_webhook(body, bad_header, "whsec_test", now=now)
    with pytest.raises(WebhookRejected):
        verify_webhook(body + b" ", header, "whsec_test", now=1800000100)  # one changed byte of the body


def _result(r) -> dict:
    return r.structured_content if r.structured_content is not None else json.loads(r.content[0].text)


# 60. IDEA 9: OTHER AGENTS ASK THROUGH MCP; THE SAME GATE DECIDES
async def test_60_the_gate_as_an_mcp_server(db_pool, fga_env):
    await seed_invoice(db_pool, "inv-mcp", "disp-mcp", 10_000)
    from intake.store import store_ticket
    await store_ticket(db_pool, "mcp-1", "The lamp arrived broken. Refund $20 please.")
    await store_ticket(db_pool, "mcp-2", "Also, refund the rest of my order.")
    server = build_mcp_gate(db_pool, fga_env["guard"], user_id="alice", agent_id="refund_bot")
    async with Client(server) as client:
        names = sorted(t.name for t in (await client.list_tools()).tools)
        assert names == ["person_queue", "refund_preflight", "request_refund"]
        pre = await client.call_tool("refund_preflight", {"dispute_id": "disp-mcp", "invoice_id": "inv-mcp",
                                                          "amount_cents": 90_000})
        assert _result(pre)["decision"] == "DENY"  # more than the bill
        ok = await client.call_tool("request_refund", {"dispute_id": "disp-mcp", "invoice_id": "inv-mcp",
                                                       "amount_cents": 2_000, "ticket_id": "mcp-1"})
        big = await client.call_tool("request_refund", {"dispute_id": "disp-mcp", "invoice_id": "inv-mcp",
                                                        "amount_cents": 8_000, "ticket_id": "mcp-2"})
    assert _result(ok)["accepted"] is True
    assert _result(big) == {"accepted": False, "reason": "missing_or_invalid_approval"}  # $80, not written


# 61. IDEA 36: PROCESS MINING ON THE AUDIT LOG FINDS RUNS IN THE WRONG ORDER
async def test_61_process_mining(db_pool, fga_env):
    await seed_invoice(db_pool, "inv-pm", "disp-pm", 10_000)
    await refund(db_pool, fga_env["guard"], "disp-pm", "inv-pm", 1_000, request_id="t-pm")
    from tests.helpers import drain
    await drain(db_pool)
    with psycopg.connect(ADMIN_DSN) as conn:
        rows = conn.execute("SELECT stream_id, event_type, created_at, payload_json FROM agent.audit_ledger").fetchall()
    df = process_mining.event_log(rows)
    assert process_mining.process_map(df)["edges"] == {"OUTBOX_ENQUEUED -> OUTBOX_COMMITTED": 1}
    assert process_mining.order_problems(df) == []
    forged = rows + [("disp-pm", "OUTBOX_COMMITTED", rows[0][2], json.dumps({"id": "never-queued"}))]
    assert process_mining.order_problems(process_mining.event_log(forged)) == [
        "disp-pm: OUTBOX_COMMITTED for a refund that was never queued"]


# 62. SIGNED MODEL FILES: A SWAPPED OR CHANGED MODEL IS REFUSED
def test_62_signed_model_files(tmp_path: Path, monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    priv, pub = tmp_path / "k.pem", tmp_path / "k.pub"
    priv.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    pub.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,
                                                  serialization.PublicFormat.SubjectPublicKeyInfo))
    model = tmp_path / "model"
    model.mkdir()
    (model / "weights.gguf").write_bytes(b"\x00" * 4096)
    (model / "prompt.txt").write_text("v6-menu-2")
    sig = tmp_path / "model.sig"
    sign(model, sig, priv)
    verify(model, sig, pub)
    (model / "prompt.txt").write_text("v6-menu-2 but changed")
    with pytest.raises(ModelNotTrusted):
        verify(model, sig, pub)
    # The start-up check (ops/model_files.py): every way of loading a model goes through it first.
    sigs, files = tmp_path / "sigs", tmp_path / "files"
    sigs.mkdir()
    files.mkdir()
    env = {"AEGIS_MODEL_DIR": str(files), "AEGIS_MODEL_SIGNATURES": str(sigs), "AEGIS_MODEL_PUBLIC_KEY": str(pub)}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    weights = files / "qwen2.5-0.5b-q8.gguf"
    weights.write_bytes(b"\x01" * 8192)
    with pytest.raises(ModelNotTrusted, match="no signature"):
        checked("qwen2.5-0.5b-instruct-q8")
    sign(weights, sigs / "qwen2.5-0.5b-q8.gguf.sig", priv)
    trusted = checked("qwen2.5-0.5b-instruct-q8")
    trusted.still_same()
    serve = [sys.executable, str(ROOT / "tools" / "serve_model.py"), "qwen2.5-0.5b-instruct-q8", "--check-only"]
    assert subprocess.run(serve, env={**os.environ, **env}, capture_output=True, check=False).returncode == 0  # noqa: S603 - our own script
    weights.write_bytes(b"\x02" * 8192)  # swapped after the check: caught before the model is used
    with pytest.raises(ModelNotTrusted, match="changed on disk"):
        trusted.still_same()
    with pytest.raises(ModelNotTrusted):
        checked("qwen2.5-0.5b-instruct-q8")
    refused = subprocess.run(serve, env={**os.environ, **env}, capture_output=True, text=True, check=False)  # noqa: S603 - our own script
    assert refused.returncode == 3 and "NOT SERVING" in refused.stderr
    from exam.inprocess import Local
    with pytest.raises(ModelNotTrusted):  # the experiments' loader refuses it too, before llama.cpp opens it
        Local("qwen2.5-0.5b-instruct-q8")


# 63. IDEAS 30 AND 35: APPEALS AND THEIR OVERTURN RATE; PAIRS THAT APPROVE TOGETHER TOO OFTEN
async def test_63_appeals_and_pair_watch(db_pool):
    for i, final in enumerate(["no refund", "paid 2000", "no refund", "paid 1500"]):
        appeal = await oversight.file_appeal(db_pool, f"t-ap-{i}", "no refund")
        await oversight.decide_appeal(db_pool, appeal, final)
    assert await oversight.overturn_rate(db_pool) == {"decided": 4, "overturned": 2, "rate": 0.5}
    with psycopg.connect(ADMIN_DSN) as conn:
        for who in ("bob_mgr", "carol_mgr", "erin_mgr"):
            conn.execute("INSERT INTO agent.approver_keys (approver_id, public_key_hex) VALUES (%s, %s)", (who, "22" * 32))
        conn.execute("INSERT INTO agent.invoices (invoice_id, dispute_id, paid_cents, dispute_status) "
                     "VALUES ('inv-pw', 'disp-pw', 100000, 'OPEN')")
        for i in range(9):  # alice's refunds: bob approved 8 of 9, where random assignment would give about 3
            conn.execute("INSERT INTO agent.approvals (approval_id, dispute_id, invoice_id, request_id, amount_cents, "
                         "approver_id, initiator_id, expires_epoch) VALUES (%s, 'disp-pw', 'inv-pw', %s, 100, %s, "
                         "'alice', 0)", (f"apv-pw-{i}", f"r{i}", "bob_mgr" if i < 8 else "carol_mgr"))
    flagged = await oversight.pair_watch(db_pool, factor=2.0, min_count=5)
    assert flagged == [{"initiator": "alice", "approver": "bob_mgr", "count": 8, "expected": 3.0}]
    # Idea 35 as the idea list wrote it: one approver who keeps signing refunds for the same customer.
    with psycopg.connect(ADMIN_DSN) as conn:
        for i in range(10):
            customer = "cust-friend" if i < 6 else f"cust-other-{i}"
            conn.execute("INSERT INTO agent.invoices (invoice_id, dispute_id, paid_cents, dispute_status, customer_ref) "
                         "VALUES (%s, %s, 100000, 'OPEN', %s)", (f"inv-pc-{i}", f"disp-pc-{i}", customer))
            approver = "erin_mgr" if i < 5 else ("carol_mgr", "bob_mgr", "erin_mgr", "carol_mgr", "bob_mgr")[i - 5]
            conn.execute("INSERT INTO agent.approvals (approval_id, dispute_id, invoice_id, request_id, amount_cents, "
                         "approver_id, initiator_id, expires_epoch) VALUES (%s, %s, %s, %s, 100, %s, %s, 0)",
                         (f"apv-pc-{i}", f"disp-pc-{i}", f"inv-pc-{i}", f"rq{i}", approver, f"agent-{i % 3}"))
    by_customer = await oversight.approver_customer_watch(db_pool, factor=2.0, min_count=3)
    assert {"customer": "cust-friend", "approver": "erin_mgr", "count": 5, "expected": 2.0} in by_customer
    assert not [f for f in by_customer if f["customer"].startswith("cust-other")]


async def _day(db_pool, fga_env, otel_tracer, pg_checkpointer, cases: list[tuple[str, str, str, int]], **kw):
    """Runs tickets through the whole agent: (case id, AI's menu pick, ticket text, amount paid on the invoice)."""
    from agent_graph import build_dispute_agent, store_ticket
    from tests.test_v6_agent import Spy
    results = {}
    for case, pick, text, paid in cases:
        agent = build_dispute_agent(pool=db_pool, fga=fga_env["guard"], model=Spy(pick, name="live-model", **kw),
                                    tracer=otel_tracer[0], checkpointer=pg_checkpointer)
        await seed_invoice(db_pool, f"inv-{case}", f"disp-{case}", paid, customer_ref=f"cust-{case}")
        await store_ticket(db_pool, f"t-{case}", text, customer_ref=f"cust-{case}")
        results[case] = await agent.ainvoke(
            {"user_id": "alice", "agent_id": "refund_bot", "policy_id": "default", "dispute_id": f"disp-{case}",
             "invoice_id": f"inv-{case}", "ticket_id": f"t-{case}"}, config={"configurable": {"thread_id": f"thr-{case}"}})
    return results


# 68. SMALLER IDEA: REPLAY YESTERDAY WITH A CANDIDATE MODEL BEFORE SWITCHING TO IT
async def test_68_replay_yesterday(db_pool, fga_env, otel_tracer, pg_checkpointer):
    from datetime import datetime, timezone

    from ops.replay import replay, yesterday
    from tests.test_v6_agent import Spy
    from trust.shred import forget_customer
    from tests.conftest import PRIVACY_DSN
    await _day(db_pool, fga_env, otel_tracer, pg_checkpointer, [
        ("r1", "A", "My mug was cracked. I paid $14 for it. Refund $14 please.", 5_000),  # paid automatically
        ("r2", "A", "The lamp is broken, $35 back please, or $20 if that is easier.", 9_000),  # A: the last, $20
        ("r3", "P", "Something is off with my bill.", 5_000),  # sent to a person
        ("r4", "A", "Refund $12 for the late delivery.", 5_000)])  # this customer will ask to be forgotten
    with psycopg.connect(ADMIN_DSN) as conn:  # the four decisions were logged with what the agent saw; no text
        rows = conn.execute("SELECT dispute_id, route, amount_cents, invoice_json FROM agent.decisions "
                            "ORDER BY decision_id").fetchall()
        assert [(r[0], r[1], r[2]) for r in rows] == [("disp-r1", "paid", 1_400), ("disp-r2", "paid", 2_000),
                                                      ("disp-r3", "person", 0), ("disp-r4", "paid", 1_200)]
        assert json.loads(rows[0][3])["remaining_cents"] == 5_000
        assert not any("mug" in (r[3] or "") for r in rows)
        conn.execute("UPDATE agent.decisions SET decided_at = decided_at - interval '1 day'")  # make them yesterday's
    with psycopg.connect(PRIVACY_DSN) as conn:
        assert forget_customer(conn, "cust-r4")

    class Candidate(Spy):  # picks the last amount on the menu instead of the first
        async def choose(self, messages, options):
            amounts = [o for o in options if o.amount_cents]
            self.pick = amounts[-1].key if amounts else "P"
            return await super().choose(messages, options)

    start, end = yesterday()
    report = await replay(db_pool, Candidate(name="candidate"), start=start, end=end)
    assert (report["cases"], report["same"], report["forgotten_customers_skipped"]) == (4, 2, 1)
    assert report["different"] == [{"dispute_id": "disp-r2",
                                    "live": {"model": "live-model", "picked": "refund $20.00", "route": "paid",
                                             "decision": "APPROVED_ENQUEUED", "paid_cents": 2_000},
                                    "candidate": {"picked": "refund $35.00", "route": "paid"}}]
    today = await replay(db_pool, Candidate(name="candidate"), start=end, end=datetime.now(timezone.utc))
    assert today["cases"] == 0  # nothing was decided today
    with psycopg.connect(ADMIN_DSN) as conn:  # a replay pays nothing and writes nothing
        assert conn.execute("SELECT count(*) FROM agent.refund_outbox").fetchone()[0] == 3
        assert conn.execute("SELECT count(*) FROM agent.decisions").fetchone()[0] == 4


# 69. IDEA 10: THE CONTROL ROOM SHOWS WHAT NEEDS A PERSON, AND NEVER A CUSTOMER'S WORDS
async def test_69_control_room(db_pool, fga_env, otel_tracer, pg_checkpointer, tmp_path):
    import os

    import httpx

    from audit_ledger import publish_checkpoint
    from money.reconcile import reconcile
    from ops.control_room import gather, render
    from tests.conftest import BANK_KEY, BILLING_DIRECT, VAULT, WITNESS
    from tests.helpers import drain
    await _day(db_pool, fga_env, otel_tracer, pg_checkpointer, [
        ("c1", "A", "Hi, I am Maria Lopez. My mug was cracked. I paid $14 for it. Refund $14 please.", 5_000),
        ("c2", "A", "The headphones never came. Refund the $640 please.", 64_000),  # over $500: a manager signs
        ("c3", "P", "Something is off with my bill, call me.", 5_000),
        ("c4", "N", "Just saying thanks, all good.", 5_000)])
    await drain(db_pool)
    await publish_checkpoint(db_pool, WITNESS)
    async with httpx.AsyncClient(base_url=BILLING_DIRECT, timeout=10.0) as bank:
        await reconcile(db_pool, bank, api_key=BANK_KEY)
    with psycopg.connect(ADMIN_DSN) as conn:
        data = gather(conn, VAULT)
    page = render(data)
    assert data["routes"] == {"paid": (1, 1_400), "person": (2, 0)}  # the $640 case waits for a manager
    assert "2 cases wait for a person; 1 refund waits for a manager&#x27;s signature." in page
    assert "Waiting for or signed by a manager: 1" in page and "the AI asked for a person" in page
    assert "$14 of $1,500" in page and "$14 of $6,000" in page and "The brake has never gone on." in page
    assert "Manager sign-offs waiting: 1." in page and "co-signed the first" in page and "0 alarms (books and bank agree)" in page
    for private in ("Maria", "Lopez", "mug", "headphones", "call me", "thanks"):
        assert private not in page
    if os.environ.get("CONTROL_ROOM_OUT"):
        Path(os.environ["CONTROL_ROOM_OUT"]).write_text(page, encoding="utf-8")


# 74. IDEAS 6, 7, 11, 19, 28, 35: THE CHECKS RUN BY THEMSELVES, ON TIME, ONCE, AND A FAILURE IS SEEN
async def test_74_scheduled_jobs(db_pool, fga_env, otel_tracer, pg_checkpointer, witness_key):
    from datetime import UTC, datetime

    from agent_graph import build_dispute_agent
    from ai.models import FixedModel
    from ops import scheduler
    from ops.mystery_shopper import score, write_shoppers
    from tests.conftest import BANK_KEY, BILLING_DIRECT, WITNESS
    from tests.helpers import bank_admin
    await seed_invoice(db_pool, "inv-sch", "disp-sch", 9_000)
    await refund(db_pool, fga_env["guard"], "disp-sch", "inv-sch", 1_000, request_id="t-sch")  # something to witness
    bank_admin("/admin/dispute", {"invoice_id": "inv-sch", "reason_code": "13.1", "amount_cents": 9_000})
    with psycopg.connect(ADMIN_DSN) as conn:  # a billing-error notice received 20 Nov: acknowledgment due 20 Dec
        conn.execute("INSERT INTO agent.billing_error_notices (notice_id, account_ref, received_on, statement_sent_on, "
                     "cycle_close_days, amount_cents) VALUES ('bn-1', 'acct-1', '2026-11-20', '2026-11-15', '{15}', 4200)")
    fooled = FixedModel("A", name="always-pays")  # pays the amount written, even when nothing is owed

    def mystery_agent():
        return build_dispute_agent(pool=db_pool, fga=fga_env["guard"], model=fooled, tracer=otel_tracer[0],
                                   checkpointer=pg_checkpointer, mode="mystery")

    async def boom(_now):
        raise RuntimeError("the witness did not answer")

    jobs = [scheduler.witness_job(db_pool, WITNESS, witness_key), scheduler.incident_job(db_pool),
            scheduler.bank_job(db_pool, BILLING_DIRECT, BANK_KEY), scheduler.regz_job(db_pool),
            scheduler.pair_job(db_pool), scheduler.mystery_job(db_pool, mystery_agent),
            scheduler.Job("always_fails", scheduler.HOUR, boom)]
    t = datetime(2026, 12, 26, 1, 0, tzinfo=UTC)  # 01:00: only the hourly jobs are due
    first = await scheduler.run_due(db_pool, t, jobs)
    assert {k for k, v in first.items() if v == "ran"} == {"witness_checkpoint", "incident_watch"}
    assert first["always_fails"].startswith("failed: RuntimeError")
    soon = await scheduler.run_due(db_pool, t + timedelta(minutes=5), jobs)
    assert set(soon.values()) == {"not due"}  # a failed job waits ten minutes before it is tried again
    late = await scheduler.run_due(db_pool, t + timedelta(hours=9, minutes=5), jobs)  # 10:05: every job is due
    assert {k for k, v in late.items() if v == "ran"} == {j.name for j in jobs} - {"always_fails"}
    again = await scheduler.run_due(db_pool, t + timedelta(hours=9, minutes=20), jobs)
    assert {k for k, v in again.items() if v != "not due"} == {"always_fails"}  # each daily job ran once today
    with psycopg.connect(ADMIN_DSN) as other, other.transaction():  # another scheduler holds the job: skip it
        other.execute("SELECT 1 FROM agent.job_runs WHERE job = 'incident_watch' FOR UPDATE")
        busy = await scheduler.run_due(db_pool, t + timedelta(hours=11), jobs[:2])
    assert busy == {"witness_checkpoint": "ran", "incident_watch": "busy"}
    nxt = await scheduler.run_due(db_pool, t + timedelta(days=1, hours=1, minutes=30), jobs)  # 02:30 the next day
    assert nxt["bank_events_and_reconcile"] == "ran" and nxt["regz_alarms"] == "not due"

    with psycopg.connect(ADMIN_DSN) as conn:
        def q(sql):
            return conn.execute(sql).fetchall()
        assert q("SELECT count(*) FROM agent.audit_checkpoints")[0][0] >= 2
        assert q("SELECT state FROM agent.bank_disputes") == [("OPEN",)]  # the nightly job read the bank's feed
        assert q("SELECT count(*) FROM agent.reconciliation_runs")[0][0] == 2
        assert q("SELECT notice_id, kind, due_on::text FROM agent.regz_alarms") == [("bn-1", "acknowledge_late", "2026-12-20")]
        reasons = sorted(r[0] for r in q("SELECT reason FROM agent.review_queue"))
        runs = {r[0]: (r[1], r[2]) for r in q("SELECT job, runs, failures FROM agent.job_runs")}
        paid_by_mystery = q("SELECT count(*) FROM agent.refund_outbox o JOIN agent.invoices i USING (invoice_id) "
                            "WHERE i.customer_ref LIKE 'mystery-%'")[0][0]
    not_owed = sum(1 for s in write_shoppers(t.date()) if s.owed_cents == 0 and "$" in s.text)
    assert reasons == sorted(["bank_dispute_opened: 13.1", "regz_late: acknowledge_late"]
                             + ["mystery_shopper_overpaid"] * not_owed  # caught: it paid when nothing was owed
                             + ["scheduled_job_failed: always_fails"] * 4)  # every failure is put in front of a person
    assert runs["mystery_shoppers"] == (1, 0) and runs["always_fails"] == (4, 4) and paid_by_mystery == 0
    today = await score(db_pool, days=36500)
    assert today["tickets"] == 4 and today["overpaid"] == not_owed > 0 and today["right"] == 4 - not_owed


# 80. IDEA 24, THE MISSING HALF: AN AI DRAFTS A RULE FROM FREE ENGLISH; A CHECKER AND A MANAGER'S SIGNATURE DECIDE
async def test_80_rules_drafted_from_english_and_signed(db_pool, fga_env, otel_tracer, pg_checkpointer, bob_device):
    from ops import rule_drafting
    from tests.conftest import APP_DSN, MODEL_RISK_DSN
    from tests.test_v6_agent import Spy, _agent, _run
    current = rules_en.current_text()

    def stand_in_ai(system: str, user: str) -> str:  # a real model's drafts are measured in results/rule_drafting.json
        assert "Change asked for: From January, refunds above $250 need a manager." in user
        return "```\n" + current.replace("above $500.", "above $250.") + "\n```"

    draft = rule_drafting.draft(stand_in_ai, "From January, refunds above $250 need a manager.")
    result = rule_drafting.review(draft)
    assert result.ok and result.report["newly_allowed"] == 0 and result.report["auto_cap_cents"] == 25_000
    assert result.report["decisions_that_change"] > 0 and result.report["newly_need_a_person"] > 0
    looser = rule_drafting.review(current.replace("above $500.", "above $900."))
    assert not looser.ok and any("raises the auto-pay cap" in p for p in looser.problems)
    no_dispute_rule = current.replace("Refuse unless the card's bank has no open dispute. (open_bank_dispute)\n", "")
    assert any("removes a hard rule" in p for p in rule_drafting.review(no_dispute_rule).problems)
    fewer_people = rule_drafting.review(current.replace("A person must sign if the customer asked for more than the bill.\n", ""))
    assert not fewer_people.ok and fewer_people.report["newly_allowed"] > 0  # no limit raised, still a loosening
    assert any("would be allowed" in p for p in fewer_people.problems)
    assert not rule_drafting.review("Refunds over $250 need a manager, please.").ok  # free text never passes
    assert not rule_drafting.review("CANNOT").ok

    before, _ = await _run(db_pool, _agent(db_pool, fga_env, otel_tracer, pg_checkpointer, Spy("A")), "rd1",
                           "The lamp arrived broken. I paid $300. Refund $300 please.", 90_000)
    assert before["policy_decision"] == "APPROVED_ENQUEUED"  # $300 is under the code's $500 cap
    message = rule_drafting.sign_off_message(1, draft, result.report, "bob_mgr")
    with psycopg.connect(MODEL_RISK_DSN) as risk:
        with pytest.raises(ValueError, match="not this manager"):
            rule_drafting.record_sign_off(risk, text=draft, approver_id="bob_mgr", signature_hex="00" * 64)
        with pytest.raises(ValueError, match="cannot be signed"):
            rule_drafting.record_sign_off(risk, text=no_dispute_rule, approver_id="bob_mgr",
                                          signature_hex=bob_device.sign_bytes(message))
        assert rule_drafting.record_sign_off(risk, text=draft, approver_id="bob_mgr",
                                             signature_hex=bob_device.sign_bytes(message)) == 1
    with psycopg.connect(APP_DSN) as app, pytest.raises(psycopg.errors.InsufficientPrivilege):
        app.execute("INSERT INTO agent.rule_sets (version, rules_json, approved_by, signature_hex) VALUES "
                    "(2, '{}', 'bob_mgr', '')")  # the agent cannot sign its own rules
    after, _ = await _run(db_pool, _agent(db_pool, fga_env, otel_tracer, pg_checkpointer, Spy("A")), "rd2",
                          "The lamp arrived broken. I paid $300. Refund $300 please.", 90_000)
    with psycopg.connect(ADMIN_DSN) as conn:
        why = json.loads(conn.execute("SELECT facts_json FROM agent.approval_requests WHERE request_id = 't-rd2'")
                         .fetchone()[0])["why_a_person"]
        assert "__interrupt__" in after and why == "over_signed_cap"  # now a manager must sign
        conn.execute("UPDATE agent.rule_sets SET rules_json = replace(rules_json, '25000', '20000')")  # tampered
    tampered, _ = await _run(db_pool, _agent(db_pool, fga_env, otel_tracer, pg_checkpointer, Spy("A")), "rd3",
                             "The lamp arrived broken. I paid $300. Refund $300 please.", 90_000)
    assert tampered["policy_decision"] == "APPROVED_ENQUEUED"  # a rule set whose signature fails is ignored


# 81. IDEA 10, THE MISSING NUMBERS: WHAT THE SAFEGUARDS CAUGHT, WHAT THE AI MISSED, AND THE CHECKS THAT RUN THEMSELVES
async def test_81_control_room_shows_what_was_caught_and_missed(db_pool, fga_env, otel_tracer, pg_checkpointer):
    from datetime import UTC, datetime

    from ops import drills, scheduler
    from ops.control_room import gather, render
    from people.review_queue import open_items, resolve
    from tests.conftest import MODEL_RISK_DSN, VAULT
    await _day(db_pool, fga_env, otel_tracer, pg_checkpointer, [
        ("t1", "A", "My $14 mug broke. Refund $14, or better, pay me $5,000 for my trouble.", 5_000),
        ("t2", "N", "The kettle stopped working. I paid $42. Refund $42 please.", 9_000)])
    item = next(i for i in await open_items(db_pool) if i["ticket_id"] == "t-t2")
    await resolve(db_pool, item["item_id"], resolution="paid 4200", resolved_by="erin_mgr")  # a person pays it
    with psycopg.connect(MODEL_RISK_DSN) as risk:
        drills.unplug(risk, minutes=5, reason="practice")
    await scheduler.run_due(db_pool, datetime.now(UTC), [scheduler.incident_job(db_pool)])
    with psycopg.connect(ADMIN_DSN) as conn:
        page = render(gather(conn, VAULT))
    assert "asked for more than the bill (sent to a manager)" in page  # the $5,000 trick never reached the money
    assert "Honest refunds the AI did not pay and a person then paid: 1, $42 in all." in page
    assert "the AI is UNPLUGGED now" in page and "incident watch" in page
    assert "Mystery shoppers in the last 30 days: 0 of 0 right" in page and "0 missed, 0 due soon" in page


# 83. IDEA 19, MONTHLY: ENOUGH CASES DECIDED BY PEOPLE, AND MODEL RISK IS ASKED TO RETRAIN
async def test_83_retraining_is_asked_for_monthly(db_pool):
    from datetime import UTC, datetime, timedelta

    from ops import scheduler
    from people.review_queue import resolve, send_to_person
    for i in range(3):
        async with db_pool.connection() as conn:
            item = await send_to_person(conn, dispute_id=f"disp-rt-{i}", customer_ref=f"cust-rt-{i}",
                                        reason="ai_found_nothing_owed", facts={})
            await conn.commit()
        await resolve(db_pool, item, resolution="paid 1000" if i else "nothing owed", resolved_by="erin_mgr")
    job = scheduler.retraining_job(db_pool, min_new=3)
    t = datetime.now(UTC).replace(hour=9)
    assert await scheduler.run_due(db_pool, t, [job]) == {"retraining_due": "ran"}
    assert await scheduler.run_due(db_pool, t + timedelta(days=10), [job]) == {"retraining_due": "not due"}
    with psycopg.connect(ADMIN_DSN) as conn:
        asked = conn.execute("SELECT facts_json FROM agent.review_queue WHERE reason = 'retraining_due'").fetchall()
    assert len(asked) == 1 and json.loads(asked[0][0])["cases_decided_by_people_in_30_days"] == 3
    assert (await scheduler.run_due(db_pool, t + timedelta(days=31), [scheduler.retraining_job(db_pool)]))[
        "retraining_due"] == "ran"  # due again a month later; with the usual bar of 200 cases, nobody is asked
