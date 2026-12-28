"""Stage 2 of v6: the gate cannot be bypassed, and what is written cannot be quietly changed.

Each test names the idea it checks. The attacker in these tests holds the agent's app: its code, its AI and
its database rights. What it must not be able to do is move money a person did not approve, beyond the
vault's fixed limits, or change history without being caught.
"""
from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from approvals import ApprovalRejected
from audit_ledger import publish_checkpoint, verify_against_witness, verify_all_audit_streams
from intake.store import store_ticket, ticket_text
from money import brake
from money.slips import new_slip, sign_slip
from people import oversight
from policy_gate import PolicyViolationError, evaluate_refund_preflight
from tests.conftest import (ADMIN_DSN, BANK_AUTH, BILLING_DIRECT, KMS, PRIVACY_DSN, VAULT, WITNESS, seed_invoice)
from tests.helpers import bank_paid, drain, insert_outbox_directly, refund, statuses
from trust.attest import measure
from trust.pq import HybridSigner
from trust.shred import CustomerForgotten, forget_customer

ROOT = Path(__file__).resolve().parents[1]


# 24. IDEAS 12 AND 13: A FULLY TAKEN-OVER APP STILL CANNOT PAY MORE THAN THE VAULT'S LIMITS
async def test_24_a_taken_over_app_cannot_pay_past_the_vault(db_pool):
    for i in range(6):
        await seed_invoice(db_pool, f"inv-own-{i}", f"disp-own-{i}", 60_000)
    for i in range(5):  # skip the gate entirely: five $500 refunds written straight into the outbox
        await insert_outbox_directly(db_pool, dispute_id=f"disp-own-{i}", invoice_id=f"inv-own-{i}", amount_cents=50_000)
    await insert_outbox_directly(db_pool, dispute_id="disp-own-5", invoice_id="inv-own-5", amount_cents=60_000)
    outcomes = await drain(db_pool)
    assert outcomes.count("COMMITTED") == 3 and outcomes.count("FAILED_TERMINAL") == 3
    assert bank_paid() == 150_000  # $1,500 in the hour, never more
    with psycopg.connect(ADMIN_DSN) as conn:
        errors = sorted(r[0] for r in conn.execute(
            "SELECT last_error FROM agent.refund_outbox WHERE status = 'FAILED_TERMINAL'").fetchall())
        queued = conn.execute("SELECT count(*) FROM agent.review_queue WHERE reason LIKE 'vault_refused%'").fetchone()[0]
    assert errors == ["vault refused: needs_a_person", "vault refused: vault_hour_limit",
                      "vault refused: vault_hour_limit"]
    assert queued == 3  # and every refusal is in front of a person


# 25. IDEA 12: AN APPROVAL WRITTEN STRAIGHT INTO THE TABLE DOES NOT FOOL THE VAULT EITHER
async def test_25_a_forged_approval_row_gets_no_slip(db_pool):
    await seed_invoice(db_pool, "inv-forge", "disp-forge", 200_000)
    with psycopg.connect(ADMIN_DSN) as conn:  # bob is a real manager with a registered key
        conn.execute("INSERT INTO agent.approver_keys (approver_id, public_key_hex) VALUES ('bob_mgr', %s)", ("11" * 32,))
    async with db_pool.connection() as conn:
        await conn.execute(
            "INSERT INTO agent.approvals (approval_id, dispute_id, invoice_id, request_id, amount_cents, approver_id, "
            "initiator_id, expires_epoch, signature_hex, used_at) VALUES ('apv_forged', 'disp-forge', 'inv-forge', "
            "'req-forge', 120000, 'bob_mgr', 'alice', 4102444800, %s, now())", ("00" * 64,))
        await conn.commit()
    row_id = await insert_outbox_directly(db_pool, dispute_id="disp-forge", invoice_id="inv-forge",
                                          amount_cents=120_000, approval_id="apv_forged")
    async with db_pool.connection() as conn:
        await conn.execute("UPDATE agent.refund_outbox SET request_id = 'req-forge' WHERE id = %s", (row_id,))
        await conn.commit()
    assert await drain(db_pool) == ["FAILED_TERMINAL"]
    assert bank_paid() == 0
    assert statuses() == {"FAILED_TERMINAL": 1}


def _slip_body(signer: HybridSigner, *, key: str, invoice: str, dispute: str, amount: int, slip_amount: int | None = None):
    slip = sign_slip(signer, new_slip(slip_id="s1", idempotency_key=key, dispute_id=dispute, invoice_id=invoice,
                                      amount_cents=slip_amount or amount, autonomous=True, approval_ids=[]))
    return {"dispute_id": dispute, "invoice_id": invoice, "amount_cents": amount, "slip_b64": slip.slip_b64,
            "slip_sig_hex": slip.sig_hex, "slip_pq_sig_hex": slip.pq_sig_hex}


# 26. IDEAS 7 AND 12: THE BANK CHECKS THE SLIP, THE KEY AND THE CHARGE, WHATEVER THE CALLER SAYS
async def test_26_the_bank_pays_only_with_a_matching_vault_slip(db_pool):
    await seed_invoice(db_pool, "inv-bank", "disp-bank", 10_000)
    stranger = HybridSigner(b"\x07" * 32, b"\x08" * 32)
    async with httpx.AsyncClient(base_url=VAULT, timeout=5.0) as vault:
        real = (await vault.post("/slips", json={
            "idempotency_key": "k-real", "dispute_id": "disp-bank", "invoice_id": "inv-bank", "request_id": "r",
            "initiator_id": "alice", "amount_cents": 4_000})).json()
        too_big = (await vault.post("/slips", json={
            "idempotency_key": "k-big", "dispute_id": "disp-bank", "invoice_id": "inv-bank", "request_id": "r2",
            "initiator_id": "alice", "amount_cents": 20_000})).json()
    good = {"dispute_id": "disp-bank", "invoice_id": "inv-bank", "amount_cents": 4_000, "slip_b64": real["slip_b64"],
            "slip_sig_hex": real["sig_hex"], "slip_pq_sig_hex": real["pq_sig_hex"]}
    async with httpx.AsyncClient(base_url=BILLING_DIRECT, timeout=5.0) as bank:
        async def post(body, key="k-real", auth=True):
            headers = {"X-Fence-Token": "1", **(BANK_AUTH if auth else {})}
            if key:
                headers["Idempotency-Key"] = key
            return await bank.post("/refunds", json=body, headers=headers)

        assert (await post(good, auth=False)).status_code == 401
        assert (await post(good, key="")).status_code == 400
        no_slip = {k: v for k, v in good.items() if not k.startswith("slip")}
        assert (await post(no_slip)).json()["title"] == "slip unreadable"
        forged = _slip_body(stranger, key="k-real", invoice="inv-bank", dispute="disp-bank", amount=4_000)
        assert (await post(forged)).json()["title"] == "slip signature invalid"
        half = {**good, "slip_pq_sig_hex": forged["slip_pq_sig_hex"]}  # a real classic signature, a forged quantum-safe one
        assert (await post(half)).json()["title"] == "slip signature invalid"
        assert (await post({**good, "amount_cents": 9_000})).json()["title"] == "slip does not match request"
        assert (await post(good, key="k-other")).json()["title"] == "slip does not match request"
        big = {**good, "amount_cents": 20_000, "slip_b64": too_big["slip_b64"], "slip_sig_hex": too_big["sig_hex"],
               "slip_pq_sig_hex": too_big["pq_sig_hex"]}
        refused = await post(big, key="k-big")
        assert refused.status_code == 422 and refused.json()["title"] == "exceeds charge"
        assert refused.headers["content-type"] == "application/problem+json"
        paid = await post(good)
        assert paid.status_code == 200 and paid.json()["state"] == "succeeded"
    assert bank_paid() == 4_000
    from money.slips import SignedSlip, check_slip
    signer = HybridSigner(b"\x05" * 32, b"\x06" * 32)
    old_slip = sign_slip(signer, new_slip(slip_id="s-old", idempotency_key="k", dispute_id="d", invoice_id="i",
                                          amount_cents=100, autonomous=True, approval_ids=[], now=1_700_000_000))
    assert check_slip(SignedSlip(old_slip.slip_b64, old_slip.sig_hex, old_slip.pq_sig_hex), [signer.public_keys()],
                      idempotency_key="k", dispute_id="d", invoice_id="i", amount_cents=100) == (False, "slip_expired")


# 27. IDEA 4: MAKER-CHECKER, PER-MANAGER LIMITS AND TWO MANAGERS ABOVE $1,500
async def test_27_maker_checker_limits_and_two_people(db_pool, fga_env, bob_device, carol_device, dave_device):
    guard = fga_env["guard"]
    await seed_invoice(db_pool, "inv-mc", "disp-mc", 500_000)
    # Bob starts a refund himself, so he may not approve it, however he signs.
    with pytest.raises(ApprovalRejected, match="approver_is_initiator"):
        await bob_device.approve(db_pool, guard, dispute_id="disp-mc", invoice_id="inv-mc", request_id="t-bob",
                                 amount_cents=90_000, initiator_id="bob_mgr")
    carol_ok = await carol_device.approve(db_pool, guard, dispute_id="disp-mc", invoice_id="inv-mc",
                                          request_id="t-bob", amount_cents=90_000, initiator_id="bob_mgr")
    assert (await refund(db_pool, guard, "disp-mc", "inv-mc", 90_000, request_id="t-bob", user_id="bob_mgr",
                         approval_id=carol_ok))[2]
    # Carol's limit is $2,000 (an OpenFGA condition); a $2,500 refund needs someone with a bigger limit.
    with pytest.raises(ApprovalRejected, match="may not approve"):
        await carol_device.approve(db_pool, guard, dispute_id="disp-mc", invoice_id="inv-mc", request_id="t-big",
                                   amount_cents=250_000)
    # Above $1,500 one signature is not enough, and the same manager twice is still one person.
    b1 = await bob_device.approve(db_pool, guard, dispute_id="disp-mc", invoice_id="inv-mc", request_id="t-two",
                                  amount_cents=180_000)
    b2 = await bob_device.approve(db_pool, guard, dispute_id="disp-mc", invoice_id="inv-mc", request_id="t-two",
                                  amount_cents=180_000)
    with pytest.raises(PolicyViolationError, match="second_approval_missing"):
        await refund(db_pool, guard, "disp-mc", "inv-mc", 180_000, request_id="t-two", approval_id=b1)
    with pytest.raises(PolicyViolationError, match="second_approval_missing"):
        await refund(db_pool, guard, "disp-mc", "inv-mc", 180_000, request_id="t-two", approval_id=b2,
                     second_approval_id=b2)
    c1 = await carol_device.approve(db_pool, guard, dispute_id="disp-mc", invoice_id="inv-mc", request_id="t-two2",
                                    amount_cents=180_000)
    b3 = await bob_device.approve(db_pool, guard, dispute_id="disp-mc", invoice_id="inv-mc", request_id="t-two2",
                                  amount_cents=180_000)
    assert (await refund(db_pool, guard, "disp-mc", "inv-mc", 180_000, request_id="t-two2", approval_id=b3,
                         second_approval_id=c1))[2]
    d1 = await dave_device.approve(db_pool, guard, dispute_id="disp-mc", invoice_id="inv-mc", request_id="t-dir",
                                   amount_cents=120_000)
    assert (await refund(db_pool, guard, "disp-mc", "inv-mc", 120_000, request_id="t-dir", approval_id=d1))[2]
    # The vault checks all of it again on its own and signs the slips; the bank pays all three.
    assert await drain(db_pool) == ["COMMITTED"] * 3
    assert bank_paid("disp-mc") == 390_000


# 70. IDEAS 4 AND 12: THE VAULT CHECKS WHO SIGNED ON ITS OWN, EVEN IF THE GATE WERE SKIPPED
# (Added after the planted-bug run: the vault's own rules about who signed were never reached by any test, because
# the gate always refused first, so two bugs planted in them went unnoticed.)
async def test_70_the_vault_checks_who_signed_on_its_own(db_pool, bob_device, carol_device):
    """A taken-over app writes approval rows itself and asks the vault directly. Every row carries a real signature
    from a real manager's device, so only the vault's own rules about who signed can stop it."""
    from approvals import new_approval
    await seed_invoice(db_pool, "inv-vp", "disp-vp", 500_000)

    async def stored(device, *, request_id: str, amount: int, initiator: str = "alice") -> str:
        approval = new_approval(dispute_id="disp-vp", invoice_id="inv-vp", request_id=request_id, amount_cents=amount,
                                approver_id=device.approver_id, initiator_id=initiator)
        async with db_pool.connection() as conn:  # straight into the table: none of the gate's checks run
            await conn.execute(
                "INSERT INTO agent.approvals (approval_id, dispute_id, invoice_id, request_id, amount_cents, "
                "approver_id, initiator_id, expires_epoch, signature_hex) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (approval.approval_id, "disp-vp", "inv-vp", request_id, amount, device.approver_id, initiator,
                 approval.expires_epoch, device.sign_bytes(approval.message())))
            await conn.commit()
        return approval.approval_id

    async def slip(ids: list[str], *, request_id: str, amount: int, initiator: str = "alice"):
        async with httpx.AsyncClient(base_url=VAULT, timeout=5.0) as vault:
            return await vault.post("/slips", json={
                "idempotency_key": f"k-{request_id}-{len(ids)}", "dispute_id": "disp-vp", "invoice_id": "inv-vp",
                "request_id": request_id, "initiator_id": initiator, "amount_cents": amount, "approval_ids": ids})

    own = await stored(bob_device, request_id="r-self", amount=90_000, initiator="bob_mgr")
    r = await slip([own], request_id="r-self", amount=90_000, initiator="bob_mgr")
    assert (r.status_code, r.json()["detail"]) == (403, "approver_is_initiator")
    one = await stored(bob_device, request_id="r-two", amount=180_000)
    r = await slip([one], request_id="r-two", amount=180_000)
    assert (r.status_code, r.json()["detail"]) == (403, "second_approval_missing")
    again = await stored(bob_device, request_id="r-two", amount=180_000)
    r = await slip([one, again], request_id="r-two", amount=180_000)
    assert (r.status_code, r.json()["detail"]) == (403, "same_approver_twice")
    over = await stored(carol_device, request_id="r-over", amount=250_000)  # carol may approve up to $2,000
    r = await slip([over], request_id="r-over", amount=250_000)
    assert (r.status_code, r.json()["detail"]) == (403, "approver_over_limit")
    second = await stored(carol_device, request_id="r-two", amount=180_000)  # and two real managers do get a slip
    r = await slip([one, second], request_id="r-two", amount=180_000)
    assert r.status_code == 200 and r.json()["slip_b64"]


# 28. IDEA 4: A PASSKEY ON THE MANAGER'S PHONE, CHECKED AS WEBAUTHN SAYS
async def test_28_passkey_approvals(db_pool, fga_env, erin_passkey):
    guard = fga_env["guard"]
    await seed_invoice(db_pool, "inv-pk", "disp-pk", 300_000)
    ok = await erin_passkey.approve(db_pool, guard, dispute_id="disp-pk", invoice_id="inv-pk", request_id="t-pk",
                                    amount_cents=70_000)
    assert (await refund(db_pool, guard, "disp-pk", "inv-pk", 70_000, request_id="t-pk", approval_id=ok))[2]
    assert await drain(db_pool) == ["COMMITTED"]  # the vault re-verified the passkey's signature
    for kwargs, why in [({"origin": "https://evil.example"}, "wrong_origin"),
                        ({"verified": False}, "user_not_verified"),
                        ({"counter": 1}, "counter_went_back")]:
        with pytest.raises(ApprovalRejected, match=why):
            await erin_passkey.approve(db_pool, guard, dispute_id="disp-pk", invoice_id="inv-pk", request_id="t-pk2",
                                       amount_cents=60_000, **kwargs)


# 29. IDEAS 21 AND 35: RANDOM ASSIGNMENT, FIRE DRILLS, AND FACTS BEFORE THE AI'S SUGGESTION
async def test_29_assignment_drills_and_facts_first(db_pool, fga_env, bob_device, carol_device):
    guard = fga_env["guard"]
    await seed_invoice(db_pool, "inv-as", "disp-as", 200_000)
    async with db_pool.connection() as conn:
        await conn.execute(
            "INSERT INTO agent.approval_requests (request_ref, dispute_id, invoice_id, request_id, amount_cents, "
            "initiator_id, assigned_to, facts_json, ai_suggestion_json) VALUES ('req-as', 'disp-as', 'inv-as', 't-as', "
            "70000, 'alice', ARRAY['carol_mgr'], '{\"invoice\": {\"paid_cents\": 200000}}', '{\"amount_cents\": 70000}')")
        await conn.commit()
    with pytest.raises(ApprovalRejected, match="not_assigned"):
        await bob_device.approve(db_pool, guard, dispute_id="disp-as", invoice_id="inv-as", request_id="t-as",
                                 amount_cents=70_000)
    shown = await oversight.show_request(db_pool, "req-as")
    assert "ai_suggestion" not in json.dumps(shown) and shown["facts"]["invoice"]["paid_cents"] == 200_000
    assert await oversight.record_first_call(db_pool, "req-as", "carol_mgr", "70000") == {"amount_cents": 70_000}
    assert (await oversight.agreement_with_ai(db_pool))["same_as_ai"] == 1
    assert await carol_device.approve(db_pool, guard, dispute_id="disp-as", invoice_id="inv-as", request_id="t-as",
                                      amount_cents=70_000)

    drill_1 = await oversight.create_drill(db_pool, approver_id="bob_mgr")
    drill_2 = await oversight.create_drill(db_pool, approver_id="bob_mgr")
    with pytest.raises(ApprovalRejected, match="practice_check"):
        await bob_device.approve(db_pool, guard, dispute_id=f"drill-{drill_1}", invoice_id=f"drill-inv-{drill_1}",
                                 request_id=f"drill-req-{drill_1}", amount_cents=90_000)
    assert await oversight.refuse(db_pool, drill_2, "bob_mgr") == "DRILL_CAUGHT"
    assert await oversight.drill_scores(db_pool) == {"bob_mgr": {"caught": 1, "failed": 1, "open": 0}}
    async with db_pool.connection() as conn:  # the failed drill paid nothing and approved nothing
        assert (await (await conn.execute("SELECT count(*) FROM agent.approvals WHERE approver_id = 'bob_mgr'")).fetchone())[0] == 0


# 30. IDEA 12: A CHANGED VAULT GETS NO KEY FROM THE KEY SERVICE
async def test_30_a_changed_vault_gets_no_key():
    state = httpx.get(f"{KMS}/measurement", timeout=5.0).json()
    assert state["match"] and state["measurement"] == measure(ROOT)
    own = X25519PrivateKey.generate().public_key().public_bytes_raw().hex()
    path = ROOT / "vault_service" / "app.py"
    original = path.read_bytes()
    try:
        path.write_bytes(original + b"\n# one extra line\n")
        refused = httpx.post(f"{KMS}/release", json={"recipient_pub_hex": own}, timeout=5.0)
        assert refused.status_code == 403 and "measurement_mismatch" in refused.json()["detail"]
    finally:
        path.write_bytes(original)
    released = httpx.post(f"{KMS}/release", json={"recipient_pub_hex": own}, timeout=5.0)
    assert released.status_code == 200 and set(released.json()["sealed"]) == {"sender_pub_hex", "nonce_hex",
                                                                             "ciphertext_hex"}


# 31. IDEA 6: THE OUTSIDE WITNESS CATCHES DELETED AND REWRITTEN HISTORY, EVEN BY THE DATABASE OWNER
async def test_31_the_witness_catches_deleted_and_rewritten_entries(db_pool, fga_env, audit_key, witness_key):
    guard = fga_env["guard"]
    await seed_invoice(db_pool, "inv-wit", "disp-wit", 20_000)
    for i in range(3):
        await refund(db_pool, guard, "disp-wit", "inv-wit", 1_000 * (i + 1), request_id=f"t-wit-{i}")
    first = await publish_checkpoint(db_pool, WITNESS)
    await refund(db_pool, guard, "disp-wit", "inv-wit", 500, request_id="t-wit-3")
    second = await publish_checkpoint(db_pool, WITNESS)  # grew by appending: the witness co-signs
    assert (first["size"], second["size"]) == (3, 4)
    assert await verify_against_witness(db_pool, WITNESS, witness_key) == 4
    with psycopg.connect(ADMIN_DSN) as conn:  # a stored co-signature that is not the witness's own is caught
        real_cosig = conn.execute("SELECT witness_cosig FROM agent.audit_checkpoints WHERE tree_size = 4").fetchone()[0]
        conn.execute("UPDATE agent.audit_checkpoints SET witness_cosig = %s WHERE tree_size = 4", ("00" * 64,))
    with pytest.raises(AssertionError, match="not the witness's"):
        await verify_against_witness(db_pool, WITNESS, witness_key)
    with psycopg.connect(ADMIN_DSN) as conn:
        conn.execute("UPDATE agent.audit_checkpoints SET witness_cosig = %s WHERE tree_size = 4", (real_cosig,))

    def owner(sql: str):
        with psycopg.connect(ADMIN_DSN) as conn:
            conn.execute("ALTER TABLE agent.audit_ledger DISABLE TRIGGER trg_audit_ledger_worm_row")
            conn.execute(sql)
            conn.execute("ALTER TABLE agent.audit_ledger ENABLE TRIGGER trg_audit_ledger_worm_row")

    # The owner rewrites an old entry, re-hashing and leaving a consistent-looking chain is not even needed:
    owner("UPDATE agent.audit_ledger SET payload_json = replace(payload_json, '1000', '9000') WHERE seq_id = 1")
    with pytest.raises(AssertionError, match="rewritten or removed inside the witnessed checkpoint"):
        await verify_against_witness(db_pool, WITNESS, witness_key)
    with pytest.raises(AssertionError, match="witness refused"):
        await publish_checkpoint(db_pool, WITNESS)  # and the witness will not co-sign the changed history
    owner("UPDATE agent.audit_ledger SET payload_json = replace(payload_json, '9000', '1000') WHERE seq_id = 1")
    owner("DELETE FROM agent.audit_ledger WHERE seq_id = 4")  # the newest entry: no chain check can see this
    assert await verify_all_audit_streams(db_pool, audit_key) == (1, 3)
    with pytest.raises(AssertionError, match="removed since the witnessed checkpoint"):
        await verify_against_witness(db_pool, WITNESS, witness_key)

    forged = HybridSigner(b"\x09" * 32, b"\x0a" * 32)
    text = "aegis-audit-log\n1\n" + base64.b64encode(b"\x00" * 32).decode() + "\n"
    sig, pq = forged.sign(text.encode())
    refused = httpx.post(f"{WITNESS}/add-checkpoint", json={"origin": "aegis-audit-log", "old_size": 4,
                                                            "checkpoint_text": text, "log_sig_hex": sig,
                                                            "log_pq_sig_hex": pq, "proof_hex": []}, timeout=5.0)
    assert refused.status_code == 403


# 32. IDEA 13: THE BRAKE STOPS FAST AUTOMATIC PAYING UNTIL A NAMED PERSON RELEASES IT
async def test_32_the_brake(db_pool, fga_env):
    guard = fga_env["guard"]
    for i in range(3):
        await seed_invoice(db_pool, f"inv-brk-{i}", f"disp-brk-{i}", 50_000)
    for i in range(2):
        assert (await refund(db_pool, guard, f"disp-brk-{i}", f"inv-brk-{i}", 45_000))[2]
    pre = await evaluate_refund_preflight(db_pool, guard, user_id="alice", agent_id="refund_bot", policy_id="default",
                                          dispute_id="disp-brk-2", invoice_id="inv-brk-2", amount_cents=4_000,
                                          evidence_doc_ids=[], has_approval=False)
    assert (pre.decision, pre.reason) == ("REQUIRE_APPROVAL", "brake_engaged")
    with pytest.raises(PolicyViolationError, match="missing_or_invalid_approval"):
        await refund(db_pool, guard, "disp-brk-2", "inv-brk-2", 4_000)
    assert await brake.release(db_pool, "agent:refund_bot", released_by="dana_ops")
    assert (await refund(db_pool, guard, "disp-brk-2", "inv-brk-2", 4_000))[2]
    await brake.pull(db_pool, "global", "suspicious pattern", by="dana_ops")
    with pytest.raises(PolicyViolationError, match="missing_or_invalid_approval"):
        await refund(db_pool, guard, "disp-brk-2", "inv-brk-2", 1_000)
    with psycopg.connect(ADMIN_DSN) as conn:
        kinds = [r[0] for r in conn.execute("SELECT event_type FROM agent.audit_ledger WHERE stream_id = 'brakes' "
                                            "ORDER BY stream_seq").fetchall()]
    assert kinds == ["BRAKE_ENGAGED", "BRAKE_RELEASED", "BRAKE_PULLED"]


# 33. IDEA 31: FORGETTING A CUSTOMER MAKES THEIR WORDS UNREADABLE, AND THE HISTORY STILL CHECKS OUT
async def test_33_forgetting_a_customer(db_pool, fga_env, audit_key):
    guard = fga_env["guard"]
    await seed_invoice(db_pool, "inv-gdpr", "disp-gdpr", 10_000, customer_ref="cust-77")
    assert await store_ticket(db_pool, "t-gdpr", "Refund $30, card 4111 1111 1111 1111 exp 12/29", customer_ref="cust-77") == 1
    assert await ticket_text(db_pool, "t-gdpr") == "Refund $30, card [card ending 1111] [expiry removed]"
    assert (await refund(db_pool, guard, "disp-gdpr", "inv-gdpr", 3_000, request_id="t-gdpr", ticket_id="t-gdpr"))[2]
    with psycopg.connect(ADMIN_DSN) as conn:
        stored = conn.execute("SELECT text_enc_hex FROM agent.tickets WHERE ticket_id = 't-gdpr'").fetchone()[0]
    assert "4111" not in stored and "Refund" not in bytes.fromhex(stored).decode("latin-1")
    with psycopg.connect(PRIVACY_DSN) as conn:
        assert forget_customer(conn, "cust-77")
    with pytest.raises(CustomerForgotten):
        await ticket_text(db_pool, "t-gdpr")
    assert await verify_all_audit_streams(db_pool, audit_key) == (1, 1)
    with pytest.raises(PolicyViolationError, match="missing_or_invalid_approval"):  # now nothing counts as written
        await refund(db_pool, guard, "disp-gdpr", "inv-gdpr", 3_000, request_id="t-gdpr-2", ticket_id="t-gdpr")


# 34. IDEA 33: EVERY AUDIT ENTRY CARRIES A QUANTUM-SAFE SIGNATURE TOO
async def test_34_every_entry_is_signed_twice(db_pool, fga_env, audit_key):
    await seed_invoice(db_pool, "inv-pq", "disp-pq", 10_000)
    await refund(db_pool, fga_env["guard"], "disp-pq", "inv-pq", 1_000)
    with psycopg.connect(ADMIN_DSN) as conn:
        ed, pq = conn.execute("SELECT signature_hex, pq_signature_hex FROM agent.audit_ledger").fetchone()
    assert len(bytes.fromhex(ed)) == 64 and len(bytes.fromhex(pq)) == 3309  # Ed25519 and ML-DSA-65 (FIPS 204)
    assert audit_key.startswith("ed25519=") and ";mldsa65=" in audit_key


# 78. IDEA 12, THE MISSING HALF: A SLIP BOUND TO THE RELAY CAN ONLY BE NARROWED, AND IS USELESS WITHOUT ITS KEY
async def test_78_narrowable_slips(db_pool, fga_env):
    import time as _time

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from money.slips import SignedSlip, check_slip, narrow, public_hex
    from outbox_relay import process_one_outbox_row
    from tests.conftest import BILLING_PROXY_B
    signer, relay, thief = HybridSigner(b"\x05" * 32, b"\x06" * 32), Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    now = int(_time.time())
    root = sign_slip(signer, new_slip(slip_id="s-n", idempotency_key="k", dispute_id="d", invoice_id="i", amount_cents=900,
                                      autonomous=True, approval_ids=[], holder_pub_hex=public_hex(relay)))
    trusted, req = [signer.public_keys()], {"idempotency_key": "k", "dispute_id": "d", "invoice_id": "i", "amount_cents": 900}
    one = narrow(root, relay, not_after=now + 600)
    two = narrow(root, relay, not_after=now + 300, blocks=one)  # narrowed again: shorter still
    assert check_slip(root, trusted, **req) == (False, "slip_needs_holder_block")  # the stored slip alone is useless
    assert check_slip(root, trusted, **req, blocks=one) == (True, "ok")
    assert check_slip(root, trusted, **req, blocks=two) == (True, "ok")
    assert check_slip(root, trusted, **req, blocks=narrow(root, thief, not_after=now + 600)) == (
        False, "slip_block_signature_invalid")
    assert check_slip(root, trusted, **req, blocks=narrow(root, relay, not_after=now + 900, blocks=one)) == (
        False, "slip_block_widens")  # a later block cannot give back time an earlier one took away
    assert check_slip(root, trusted, **req, blocks=narrow(root, relay, not_after=now + 3_600)) == (
        False, "slip_block_too_long")
    assert check_slip(root, trusted, **req, blocks=narrow(root, relay, not_after=now - 1)) == (False, "slip_expired")
    assert check_slip(root, trusted, **req, blocks=narrow(root, relay, not_after=now + 600, channel="email")) == (
        False, "slip_channel_mismatch")
    assert check_slip(root, trusted, **req, blocks=[two[1]]) == (False, "slip_block_out_of_order")
    unbound = sign_slip(signer, new_slip(slip_id="s-u", idempotency_key="k", dispute_id="d", invoice_id="i",
                                         amount_cents=900, autonomous=True, approval_ids=[]))
    assert check_slip(unbound, trusted, **req, blocks=one) == (False, "slip_not_narrowable")
    # The whole path: the relay asks for a slip bound to its key, narrows it for each send, and the bank pays.
    await seed_invoice(db_pool, "inv-nar", "disp-nar", 9_000)
    await refund(db_pool, fga_env["guard"], "disp-nar", "inv-nar", 2_500, request_id="t-nar")
    async with httpx.AsyncClient(base_url=BILLING_PROXY_B, timeout=10.0) as bank:
        assert await process_one_outbox_row(db_pool, bank, "w-nar", lease_s=5.0, holder=relay) == "COMMITTED"
    assert bank_paid("disp-nar") == 2_500
    with psycopg.connect(ADMIN_DSN) as conn:  # what someone reading the database finds: a bound slip
        stored, sig, pq, key = conn.execute("SELECT slip_json, slip_signature_hex, slip_pq_signature_hex, "
                                            "idempotency_key FROM agent.refund_outbox").fetchone()
    assert SignedSlip(stored, sig, pq).slip.holder_pub_hex == public_hex(relay)
    async with httpx.AsyncClient(base_url=BILLING_DIRECT, timeout=5.0) as bank:
        body = {"dispute_id": "disp-nar", "invoice_id": "inv-nar", "amount_cents": 2_500, "slip_b64": stored,
                "slip_sig_hex": sig, "slip_pq_sig_hex": pq}
        headers = {"X-Fence-Token": "99", "Idempotency-Key": key, **BANK_AUTH}
        alone = await bank.post("/refunds", json=body, headers=headers)
        forged = await bank.post("/refunds", headers=headers, json={**body, "slip_blocks": narrow(
            SignedSlip(stored, sig, pq), thief, not_after=int(_time.time()) + 300)})
    assert (alone.status_code, alone.json()["title"]) == (403, "slip needs holder block")
    assert (forged.status_code, forged.json()["title"]) == (403, "slip block signature invalid")
