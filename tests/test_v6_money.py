"""Stage 4 of v6: the money side behaves like real money.

Banks settle later, fail late, repeat and reorder their messages; customers dispute with their card's bank;
incidents hit hundreds of customers at once; and saying no has a price. Each test names its idea.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import psycopg
import pytest

from agent_graph import build_dispute_agent
from ai.models import FixedModel
from intake.photos import check_photo
from intake.store import store_ticket
from money.bank_events import pull_bank_events
from money.evidence import build_packet
from money.incidents import cluster, new_bulk_mandate, record_bulk_mandate
from money.pricing import Prices, price
from money.reconcile import reconcile
from outbox_relay import process_one_outbox_row
from policy_gate import AGENT_BUCKET_CAP_CENTS, PolicyViolationError
from standards.refund_mandate import MandateRejected, intake_mandate, new_mandate, sign
from tests.c2pa_helpers import edited_after_signing, photo, recompressed, with_content_credentials
from tests.conftest import (ADMIN_DSN, BANK_AUTH, BANK_KEY, BILLING_DIRECT, BILLING_PROXY_A, BILLING_PROXY_B, TOXI,
                            seed_invoice)
from tests.helpers import bank_admin, bank_paid, drain, refund, statuses


async def _events(pool) -> dict[str, int]:
    async with httpx.AsyncClient(base_url=BILLING_DIRECT, timeout=10.0) as bank:
        return await pull_bank_events(pool, bank, api_key=BANK_KEY)


def _one(sql: str, params: tuple = ()):
    with psycopg.connect(ADMIN_DSN) as conn:
        return conn.execute(sql, params or None).fetchone()


# 35. IDEAS 7 AND 8: PENDING AT THE BANK, FAILING LATER, AND THE LEDGER FOLLOWING EVERY STEP
async def test_35_late_settlement_and_late_failure(db_pool, fga_env):
    guard = fga_env["guard"]
    await seed_invoice(db_pool, "inv-closed", "disp-closed", 10_000, card_closed=True)
    await seed_invoice(db_pool, "inv-later", "disp-later", 10_000)
    await refund(db_pool, guard, "disp-closed", "inv-closed", 3_000, request_id="t-closed")
    await refund(db_pool, guard, "disp-later", "inv-later", 2_000, request_id="t-later")
    assert sorted(await drain(db_pool)) == ["BANK_PENDING", "COMMITTED"]
    assert _one("SELECT state FROM agent.ledger_transfers WHERE amount_cents = 3000")[0] == "PENDING"
    assert _one("SELECT state FROM agent.ledger_transfers WHERE amount_cents = 2000")[0] == "POSTED"
    budget_before = _one("SELECT tokens_cents FROM agent.velocity_buckets WHERE scope_key = 'agent:refund_bot'")[0]

    bank_admin("/admin/settle", {})  # the closed card's refund fails
    paid = _one("SELECT remote_refund_id FROM billing.refunds WHERE amount_cents = 2000")[0]
    bank_admin("/admin/fail_refund", {"refund_id": paid, "reason": "account_closed"})  # weeks later, this one too
    await _events(db_pool)
    assert statuses() == {"REVERSED": 2}
    assert {r for r in psycopg.connect(ADMIN_DSN).execute(
        "SELECT amount_cents, state FROM agent.ledger_transfers").fetchall()} == {(3000, "VOIDED"), (2000, "REVERSED")}
    with psycopg.connect(ADMIN_DSN) as conn:
        reasons = sorted(r[0] for r in conn.execute("SELECT reason FROM agent.review_queue").fetchall())
    assert reasons == ["bank_could_not_pay: account_closed", "bank_could_not_pay: card_closed"]
    budget_after = _one("SELECT tokens_cents FROM agent.velocity_buckets WHERE scope_key = 'agent:refund_bot'")[0]
    assert budget_after >= min(AGENT_BUCKET_CAP_CENTS, budget_before + 5_000) - 1  # no money moved: budget back


# 36. IDEA 7: EVERY EVENT TWICE AND SHUFFLED, AND THE RESULT IS STILL RIGHT
async def test_36_duplicated_and_shuffled_bank_events(db_pool, fga_env):
    guard = fga_env["guard"]
    for i in range(4):
        await seed_invoice(db_pool, f"inv-ev-{i}", f"disp-ev-{i}", 10_000, card_closed=i % 2 == 0)
        await refund(db_pool, guard, f"disp-ev-{i}", f"inv-ev-{i}", 1_000 + i, request_id=f"t-ev-{i}")
    await drain(db_pool)
    bank_admin("/admin/settle", {})
    bank_admin("/admin/feed_chaos", {"duplicates": True, "shuffle": True, "seed": 7})
    counts = await _events(db_pool)  # 6 events: 4 refunds made, 2 settled; each delivered twice, in a shuffled order
    # 2 arrived after a newer event about the same refund and were rightly ignored (seed 7 gives this order)
    assert counts == {"applied": 4, "duplicate": 6, "stale": 2}
    assert statuses() == {"COMMITTED": 2, "REVERSED": 2}
    again = await _events(db_pool)
    assert again == {"applied": 0, "duplicate": 0, "stale": 0}


# 37. IDEA 26: THE BANK REFUNDS THROUGH A PRE-DISPUTE RULE; THE AGENT DOES NOT PAY A SECOND TIME
async def test_37_pre_dispute_refunds_and_chargebacks_never_pay_twice(db_pool, fga_env):
    guard = fga_env["guard"]
    with psycopg.connect(ADMIN_DSN) as conn:
        conn.execute("INSERT INTO billing.rdr_rules (rule_id, max_amount_cents, reason_codes) "
                     "VALUES ('small-not-received', 10000, ARRAY['13.1'])")
    await seed_invoice(db_pool, "inv-rdr", "disp-rdr", 4_000)
    await refund(db_pool, guard, "disp-rdr", "inv-rdr", 4_000, request_id="t-rdr")  # queued, not yet sent
    assert bank_admin("/admin/dispute", {"invoice_id": "inv-rdr", "reason_code": "13.1", "amount_cents": 4_000})[
        "state"] == "RDR_REFUNDED"
    await _events(db_pool)
    assert statuses() == {"FAILED_TERMINAL": 1}  # the agent's own refund was cancelled to make room
    assert await drain(db_pool) == []
    assert bank_paid("disp-rdr") == 4_000  # paid once, by the bank's rule

    await seed_invoice(db_pool, "inv-cb", "disp-cb", 9_000)
    opened = bank_admin("/admin/dispute", {"invoice_id": "inv-cb", "reason_code": "10.4", "amount_cents": 9_000})
    assert opened["state"] == "OPEN"
    await _events(db_pool)
    with pytest.raises(PolicyViolationError, match="open_bank_dispute"):
        await refund(db_pool, guard, "disp-cb", "inv-cb", 2_000)
    await seed_invoice(db_pool, "inv-cb2", "disp-cb2", 9_000)  # queued before the dispute, sent after it
    await refund(db_pool, guard, "disp-cb2", "inv-cb2", 2_000, request_id="t-cb2")
    bank_admin("/admin/dispute", {"invoice_id": "inv-cb2", "reason_code": "10.4", "amount_cents": 9_000})
    assert await drain(db_pool) == ["FAILED_TERMINAL"]  # the bank itself refuses: a chargeback is in progress
    assert bank_paid("disp-cb2") == 0
    bank_admin("/admin/close_dispute", {"dispute_ref": opened["dispute_ref"], "outcome": "LOST"})
    await _events(db_pool)
    assert _one("SELECT source, state, amount_cents FROM agent.ledger_transfers WHERE ref LIKE 'chargeback:%'") == (
        "bank_chargeback", "POSTED", 9_000)
    with pytest.raises(PolicyViolationError, match="exceeds_invoice_balance"):  # nothing is left to refund
        await refund(db_pool, guard, "disp-cb", "inv-cb", 100)


# 38. IDEA 7: NIGHTLY RECONCILIATION SETTLES WHAT CAN BE SETTLED, AND ONLY THAT
async def test_38_reconciliation(db_pool, fga_env):
    guard = fga_env["guard"]
    await seed_invoice(db_pool, "inv-rc-1", "disp-rc-1", 10_000)
    await seed_invoice(db_pool, "inv-rc-2", "disp-rc-2", 10_000)
    _, key1, _ = await refund(db_pool, guard, "disp-rc-1", "inv-rc-1", 1_500, request_id="t-rc-1")
    httpx.post(f"{TOXI}/proxies/billing_proxy_a/toxics", json={"name": "cut", "type": "limit_data", "stream": "downstream",
                                                              "toxicity": 1.0, "attributes": {"bytes": 1}}).raise_for_status()
    async with httpx.AsyncClient(base_url=BILLING_PROXY_A, timeout=3.0) as client:
        for _ in range(7):
            await process_one_outbox_row(db_pool, client, "w1", lease_s=1.0, base_backoff_s=0.01)
            await asyncio.sleep(0.15)
    httpx.post(f"{TOXI}/proxies/billing_proxy_a", json={"enabled": False}).raise_for_status()
    await refund(db_pool, guard, "disp-rc-2", "inv-rc-2", 2_500, request_id="t-rc-2")
    async with httpx.AsyncClient(base_url=BILLING_PROXY_A, timeout=2.0) as client:
        for _ in range(7):
            await process_one_outbox_row(db_pool, client, "w1", lease_s=1.0, base_backoff_s=0.01)
            await asyncio.sleep(0.15)
    assert statuses() == {"NEEDS_HUMAN": 2}  # one was paid, one never reached the bank: from here, they look alike
    async with httpx.AsyncClient(base_url=BILLING_PROXY_B, timeout=5.0) as bank:
        report = await reconcile(db_pool, bank, api_key=BANK_KEY)
    assert len(report["settled_as_paid"]) == 1 and len(report["sent_again"]) == 1 and report["alarms"] == []
    assert await drain(db_pool) == ["COMMITTED"]
    assert statuses() == {"COMMITTED": 2} and bank_paid() == 4_000


# 39. IDEA 28: AN INCIDENT, ONE MANAGER SIGNATURE, EACH INVOICE PAID ONCE
async def test_39_incident_and_bulk_mandate(db_pool, fga_env, dave_device, bob_device):
    guard = fga_env["guard"]
    texts = {f"t-inc-{i}": f"Hello, I was charged twice for my monthly subscription this morning, please fix (#{i})"
             for i in range(4)}
    texts["t-other"] = "The blender I bought arrived with a cracked jar."
    incidents = cluster(texts)
    assert incidents == [[f"t-inc-{i}" for i in range(4)]]
    invoices = [f"inv-inc-{i}" for i in range(4)]
    for i, inv in enumerate(invoices):
        await seed_invoice(db_pool, inv, f"disp-inc-{i}", 8_400)
        await store_ticket(db_pool, f"t-inc-{i}", texts[f"t-inc-{i}"])
    with pytest.raises(PolicyViolationError, match="missing_or_invalid_approval"):  # no amount written: a person
        await refund(db_pool, guard, "disp-inc-0", "inv-inc-0", 4_200, request_id="t-inc-0", ticket_id="t-inc-0")
    mandate = new_bulk_mandate(incident_id="inc-double-charge", invoice_ids=invoices, amount_cents=4_200,
                               approver_id="dave_dir")
    mid = await record_bulk_mandate(db_pool, mandate, dave_device.sign_bytes(mandate.message()))
    for i, inv in enumerate(invoices):
        assert (await refund(db_pool, guard, f"disp-inc-{i}", inv, 4_200, request_id=f"t-inc-{i}-b",
                             ticket_id=f"t-inc-{i}", bulk_mandate_id=mid))[2]
    with pytest.raises(PolicyViolationError, match="missing_or_invalid_approval"):  # once per invoice
        await refund(db_pool, guard, "disp-inc-0", "inv-inc-0", 4_200, request_id="t-inc-0-c", ticket_id="t-inc-0",
                     bulk_mandate_id=mid)
    assert await drain(db_pool) == ["COMMITTED"] * 4  # the vault checked the mandate's signature on its own
    big = new_bulk_mandate(incident_id="inc-big", invoice_ids=[f"x-{i}" for i in range(60)] + ["inv-inc-1"],
                           amount_cents=4_200, approver_id="bob_mgr")  # 61 x $42 = $2,562, above bob's $2,000
    bid = await record_bulk_mandate(db_pool, big, bob_device.sign_bytes(big.message()))
    with pytest.raises(PolicyViolationError, match="approver_over_limit"):
        await refund(db_pool, guard, "disp-inc-1", "inv-inc-1", 4_200, request_id="t-inc-1-big", ticket_id="t-inc-1",
                     bulk_mandate_id=bid)


# 40. IDEA 27: A COMPELLING EVIDENCE 3.0 PACKET FROM THE MERCHANT'S OWN HISTORY
async def test_40_compelling_evidence_packet(db_pool):
    now = datetime.now(timezone.utc)
    common = dict(card="card-777", ip="203.0.113.9", device="dev-abc", account="acct-9")
    await seed_invoice(db_pool, "inv-ce-0", "disp-ce-0", 5_000, **common)  # the disputed purchase, today
    await seed_invoice(db_pool, "inv-ce-1", "disp-ce-1", 3_000, **common, settled_days_ago=150)
    await seed_invoice(db_pool, "inv-ce-2", "disp-ce-2", 3_000, **{**common, "ip": "198.51.100.1"}, settled_days_ago=200)
    await seed_invoice(db_pool, "inv-ce-3", "disp-ce-3", 3_000, **common, settled_days_ago=60)    # too recent
    await seed_invoice(db_pool, "inv-ce-4", "disp-ce-4", 3_000, card="card-777", ip=None, device=None,
                       account="acct-9", settled_days_ago=180)                                     # no IP or device
    async with httpx.AsyncClient(base_url=BILLING_DIRECT, headers=BANK_AUTH, timeout=5.0) as bank:
        history = (await bank.get("/charges", params={"card_fingerprint": "card-777"})).json()["charges"]
    disputed = next(c for c in history if c["charge_id"] == "ch_inv-ce-0")
    packet = build_packet(disputed, history)
    assert packet.qualifies and [p["charge_id"] for p in packet.prior] == ["ch_inv-ce-2", "ch_inv-ce-1"]
    assert "matches on" in packet.summary()
    assert not build_packet(disputed, [h for h in history if h["charge_id"] != "ch_inv-ce-1"]).qualifies
    assert (now - timedelta(days=1)).year >= 2026


# 41. IDEA 25: THE PRICE OF SAYING NO, NEXT TO THE PRICE OF PAYING
def test_41_price_of_every_no():
    q = price(4_200, owed_probability=0.9)
    # pay: 4200 x 0.1 = 420. no: 0.9 x (0.15 x (2940 lost + 1500 fee + 1050 counter fee kept + 2500 work)
    #                                   + 0.2 x 6000 future value) + 400 review = 0.9 x 2398.5 + 400 = 2558.65
    assert (q.pay_cents, q.no_cents, q.cheaper) == (420, 2559, "pay")
    unlikely = price(4_200, owed_probability=0.1)
    assert unlikely.cheaper == "say no"
    assert price(4_200, Prices(dispute_fee_cents=0, counter_fee_cents=0, p_dispute_after_no=0,
                               p_customer_leaves_after_no=0, review_cost_cents=0), owed_probability=1.0).no_cents == 0


# 42. IDEA 20: THE SAME PHOTO FOR TWO CLAIMS, AND PHOTOS CHANGED AFTER THEY WERE SIGNED
async def test_42_photo_checks(db_pool):
    original = photo(seed=3)
    first = await check_photo(db_pool, photo_id="p1", ticket_id="t-ph-1", customer_ref="cust-1", image_bytes=original)
    assert first["reused_from"] == [] and first["provenance"] == "none" and not first["needs_a_person"]
    again = await check_photo(db_pool, photo_id="p2", ticket_id="t-ph-2", customer_ref="cust-2",
                              image_bytes=recompressed(original))
    assert [r["photo_id"] for r in again["reused_from"]] == ["p1"] and again["needs_a_person"]
    other = await check_photo(db_pool, photo_id="p3", ticket_id="t-ph-3", customer_ref="cust-3", image_bytes=photo(seed=11))
    assert other["reused_from"] == []
    signed = with_content_credentials(photo(seed=21))
    ok = await check_photo(db_pool, photo_id="p4", ticket_id="t-ph-4", customer_ref="cust-4", image_bytes=signed)
    assert ok["provenance"] == "valid"
    bad = await check_photo(db_pool, photo_id="p5", ticket_id="t-ph-5", customer_ref="cust-5",
                            image_bytes=edited_after_signing(signed))
    assert bad["provenance"] == "invalid" and bad["needs_a_person"]


# 43. IDEAS 22 AND 37: A SIGNED REQUEST FROM THE CUSTOMER'S OWN AI ASSISTANT
async def test_43_refund_mandates_from_shopping_assistants(db_pool, fga_env, pg_checkpointer, otel_tracer):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    guard = fga_env["guard"]
    tracer, _ = otel_tracer
    key = Ed25519PrivateKey.generate()
    with psycopg.connect(ADMIN_DSN) as conn:
        conn.execute("INSERT INTO agent.customer_keys (customer_ref, public_key_hex) VALUES ('cust-m', %s)",
                     (key.public_key().public_bytes_raw().hex(),))
    await seed_invoice(db_pool, "inv-m", "disp-m", 6_000, customer_ref="cust-m")
    await seed_invoice(db_pool, "inv-not-m", "disp-not-m", 6_000, customer_ref="cust-other")
    m = new_mandate(customer_ref="cust-m", invoice_id="inv-m", max_refund_cents=2_500, reason="One mug arrived broken.")
    ticket = await intake_mandate(db_pool, m, sign(key, m))
    with pytest.raises(MandateRejected, match="already_used"):
        await intake_mandate(db_pool, m, sign(key, m))
    forged = new_mandate(customer_ref="cust-m", invoice_id="inv-m", max_refund_cents=6_000, reason="x")
    with pytest.raises(MandateRejected, match="signature"):
        await intake_mandate(db_pool, forged, sign(Ed25519PrivateKey.generate(), forged))
    theirs = new_mandate(customer_ref="cust-m", invoice_id="inv-not-m", max_refund_cents=1_000, reason="x")
    with pytest.raises(MandateRejected, match="not_this_customers"):
        await intake_mandate(db_pool, theirs, sign(key, theirs))
    elsewhere = new_mandate(customer_ref="cust-m", invoice_id="inv-m", max_refund_cents=1_000, reason="x",
                            merchant="another-shop")
    with pytest.raises(MandateRejected, match="another_merchant"):
        await intake_mandate(db_pool, elsewhere, sign(key, elsewhere))
    expired = new_mandate(customer_ref="cust-m", invoice_id="inv-m", max_refund_cents=1_000, reason="x", ttl_seconds=-1)
    with pytest.raises(MandateRejected, match="expired"):
        await intake_mandate(db_pool, expired, sign(key, expired))
    agent = build_dispute_agent(pool=db_pool, fga=guard, model=FixedModel("A"), tracer=tracer,
                                checkpointer=pg_checkpointer)
    result = await agent.ainvoke({"user_id": "alice", "agent_id": "refund_bot", "policy_id": "default",
                                  "dispute_id": "disp-m", "invoice_id": "inv-m", "ticket_id": ticket},
                                 config={"configurable": {"thread_id": "thr-m"}})
    assert result["policy_decision"] == "APPROVED_ENQUEUED" and result["proposed_amount_cents"] == 2_500
    # A mandate never gets more than the customer asking themselves: $90 on a $60 bill is not even on the menu.
    greedy = new_mandate(customer_ref="cust-m", invoice_id="inv-m", max_refund_cents=9_000, reason="Everything broke.")
    second = await intake_mandate(db_pool, greedy, sign(key, greedy))
    more = await agent.ainvoke({"user_id": "alice", "agent_id": "refund_bot", "policy_id": "default",
                                "dispute_id": "disp-m", "invoice_id": "inv-m", "ticket_id": second},
                               config={"configurable": {"thread_id": "thr-m2"}})
    assert more["policy_decision"] == "SENT_TO_A_PERSON" and more.get("proposed_amount_cents", 0) == 0


# 44. THE FLOOD GUARD: A BURST OF TICKETS FROM ONE CUSTOMER WAITS FOR A PERSON
async def test_44_flood_guard(db_pool, fga_env, pg_checkpointer, otel_tracer):
    guard = fga_env["guard"]
    tracer, _ = otel_tracer
    agent = build_dispute_agent(pool=db_pool, fga=guard, model=FixedModel("A"), tracer=tracer,
                                checkpointer=pg_checkpointer)
    decisions = []
    for i in range(7):
        await seed_invoice(db_pool, f"inv-fl-{i}", f"disp-fl-{i}", 5_000, customer_ref="cust-flood")
        await store_ticket(db_pool, f"t-fl-{i}", "Refund $5 please, the item was late.", customer_ref="cust-flood")
        r = await agent.ainvoke({"user_id": "alice", "agent_id": "refund_bot", "policy_id": "default",
                                 "dispute_id": f"disp-fl-{i}", "invoice_id": f"inv-fl-{i}", "ticket_id": f"t-fl-{i}"},
                                config={"configurable": {"thread_id": f"thr-fl-{i}"}})
        decisions.append(r["policy_decision"])
    assert decisions == ["APPROVED_ENQUEUED"] * 5 + ["SENT_TO_A_PERSON"] * 2
    assert statuses("SELECT status, count(*) FROM agent.review_queue GROUP BY status") == {"HELD_BY_FLOOD_GUARD": 2}


# 45. IDEA 8: THE LEDGER'S CEILING HOLDS EVEN AGAINST THE APP'S OWN DATABASE RIGHTS
async def test_45_the_ledger_ceiling_is_enforced_by_the_database(db_pool, fga_env):
    await seed_invoice(db_pool, "inv-led", "disp-led", 5_000)
    await refund(db_pool, fga_env["guard"], "disp-led", "inv-led", 4_000)
    async with db_pool.connection() as conn:
        with pytest.raises(psycopg.errors.RaiseException, match="ledger limit exceeded"):
            await conn.execute("INSERT INTO agent.ledger_transfers (transfer_id, debit_account, credit_account, "
                               "amount_cents, state, source, ref) VALUES (gen_random_uuid(), 'invoice:inv-led', "
                               "'customer:x', 1001, 'POSTED', 'agent', 'sneaky')")


# 72. IDEA 27, NOW AUTOMATIC: A CARD-ABSENT FRAUD DISPUTE ARRIVES WITH ITS CE 3.0 PACKET ALREADY GATHERED
async def test_72_ce3_packet_gathered_when_the_dispute_arrives(db_pool):
    common = {"card": "card-888", "ip": "203.0.113.7", "device": "dev-xyz", "account": "acct-7"}
    await seed_invoice(db_pool, "inv-ce3-0", "disp-ce3-0", 6_000, customer_ref="cust-ce3", **common)
    await seed_invoice(db_pool, "inv-ce3-1", "disp-ce3-1", 2_000, customer_ref="cust-ce3", **common, settled_days_ago=140)
    await seed_invoice(db_pool, "inv-ce3-2", "disp-ce3-2", 2_500, customer_ref="cust-ce3",
                       **{**common, "account": "acct-other"}, settled_days_ago=300)
    await seed_invoice(db_pool, "inv-ce3-3", "disp-ce3-3", 2_500, card="card-999", ip="198.51.100.4")  # no history
    await seed_invoice(db_pool, "inv-ce3-4", "disp-ce3-4", 3_000, card="card-444")
    bank_admin("/admin/dispute", {"invoice_id": "inv-ce3-0", "reason_code": "10.4", "amount_cents": 6_000})
    bank_admin("/admin/dispute", {"invoice_id": "inv-ce3-3", "reason_code": "10.4", "amount_cents": 2_500})
    bank_admin("/admin/dispute", {"invoice_id": "inv-ce3-4", "reason_code": "13.3", "amount_cents": 3_000})  # not fraud
    await _events(db_pool)
    with psycopg.connect(ADMIN_DSN) as conn:
        stored = {r[0]: json.loads(r[1]) if r[1] else None for r in conn.execute(
            "SELECT invoice_id, evidence_json FROM agent.bank_disputes")}
        queue = {r[0]: json.loads(r[1]) for r in conn.execute("SELECT invoice_id, facts_json FROM agent.review_queue")}
        audit = [r[0] for r in conn.execute("SELECT event_type FROM agent.audit_ledger WHERE event_type LIKE 'CE3_%' "
                                            "ORDER BY seq_id")]
    assert stored["inv-ce3-0"]["qualifies"] and stored["inv-ce3-0"]["prior_charge_ids"] == ["ch_inv-ce3-2", "ch_inv-ce3-1"]
    assert queue["inv-ce3-0"]["compelling_evidence_3"]["summary"].startswith("Compelling Evidence 3.0: 2 earlier")
    assert stored["inv-ce3-3"] == {"gathered": True, "qualifies": False, "prior_charge_ids": [],
                                   "summary": "Compelling Evidence 3.0 does not apply: found 0 qualifying earlier "
                                              "purchases, 2 are needed"}
    assert stored["inv-ce3-4"] is None and "compelling_evidence_3" not in queue["inv-ce3-4"]
    assert sorted(audit) == ["CE3_PACKET_GATHERED", "CE3_PACKET_GATHERED"]


# 73. IDEA 28, THE MISSING HALF: MANY PEOPLE WRITING THE SAME COMPLAINT RAISES ONE ENGINEERING ALERT
async def test_73_engineering_alert_for_a_cluster(db_pool):
    from money.incidents import watch_for_incidents
    same = ["I was charged twice for my order this morning, please fix the double charge",
            "Charged twice for my order this morning! Fix the double charge",
            "you charged twice for my order this morning, double charge on my card",
            "I see I was charged twice for my order this morning - a double charge"]
    for i, text in enumerate(same + ["The lamp arrived with a scratch on the base.", "Where is my parcel? It is late."]):
        await store_ticket(db_pool, f"t-eng-{i}", text, customer_ref=f"cust-eng-{i}")
    sent: list[dict] = []

    def hook(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(hook)) as http:
        first = await watch_for_incidents(db_pool, webhook_url="https://hooks.example/eng", http=http)
        assert [(a["size"], a["new"], a["notified"]) for a in first] == [(4, True, "sent")]
        assert "charged twice" in first[0]["common_words"] and "double charge" in first[0]["common_words"]
        assert await watch_for_incidents(db_pool, webhook_url="https://hooks.example/eng", http=http) == []  # no repeat
        for i, text in enumerate(["Charged twice for my order this morning, double charge again",
                                  "I was charged twice for my order this morning, the double charge is wrong"], 6):
            await store_ticket(db_pool, f"t-eng-{i}", text, customer_ref=f"cust-eng-{i}")
        grown = await watch_for_incidents(db_pool, webhook_url="https://hooks.example/eng", http=http)
    assert [(a["alert_id"], a["size"], a["new"]) for a in grown] == [(first[0]["alert_id"], 6, False)]
    assert len(sent) == 1 and set(sent[0]) == {"alert_id", "size", "common_words"}  # ids and shared words only
    assert not any(text.lower() in json.dumps(sent).lower() for text in same)  # no customer's whole message
    with psycopg.connect(ADMIN_DSN) as conn:
        assert conn.execute("SELECT size, notified, status FROM agent.engineering_alerts").fetchall() == [(6, "sent", "OPEN")]


# 82. IDEA 16, FLOODING: MANY FAKE CUSTOMERS AND A FULLY FOOLED AI; THE BRAKE STOPS THE MONEY AT $900
async def test_82_many_fake_customers_hit_the_brake(db_pool, fga_env, otel_tracer, pg_checkpointer):
    from tests.test_flood_measure import flood, money_out
    out = await flood(db_pool, fga_env, otel_tracer, pg_checkpointer,
                      [(f"cust-fake-{i}", "My order arrived broken. Please refund $25.", 2_500) for i in range(45)])
    money = money_out()
    assert money["brake_on"] and money["cents"] == 90_000 and out["paid"] == 36  # $900 in 15 minutes, then a person
    assert out["paid"] + sum(v for k, v in out.items() if k != "paid") == 45
