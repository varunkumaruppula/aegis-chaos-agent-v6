"""Plants one bug at a time, runs the whole test suite, and records whether any test noticed (mutation testing).

Start the stack (the services run this folder's code, mounted read-only):
    docker compose up -d
Then:
    python tools/plant_bugs.py results/planted_bugs.json [NAME ...]   (no names: all of them)
Every file is restored after each bug, also when the run is interrupted.
"""
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
COMPOSE = ["docker", "compose", "-f", "docker-compose.yml"]

# (name, what the bug means in plain words, file, text before, text after)
BUGS = [
    # ---- v4 and v5 protections (targets moved to where the v6 code has them) ----
    ("billing_ignores_fence", "The bank accepts an old worker's late request",
     "billing_service/app.py", "if x_fence_token < fence:", "if False:"),
    ("billing_forgets_replays", "The bank does not recognise a refund it already made",
     "billing_service/app.py", "                if existing:", "                if False:"),
    ("relay_never_asks_first", "A retrying worker posts again instead of asking whether the refund exists",
     "outbox_relay.py", 'if row["attempts"] > 1:', "if False:"),
    ("relay_commit_without_fence", "A slow worker may mark a refund done after another worker took over",
     "outbox_relay.py",
     "    updated_at       = now()\nWHERE id = %(id)s AND fence_version = %(expected_fence)s;\n\"\"\"\n\nFENCED_TERMINAL_SQL",
     "    updated_at       = now()\nWHERE id = %(id)s;\n\"\"\"\n\nFENCED_TERMINAL_SQL"),
    ("relay_retries_422_forever", "A request the bank calls invalid is retried instead of given up",
     "outbox_relay.py", "code not in (408, 409, 429)", "code not in (408, 409, 422, 429)"),
    ("gate_skips_evidence", "Evidence the user may no longer see still justifies a refund",
     "policy_gate.py", "        evidence_ok = set(evidence_doc_ids).issubset(", "        evidence_ok = True or set(evidence_doc_ids).issubset("),
    ("gate_token_reusable", "One manager approval can be used again",
     "approvals.py", "WHERE approval_id = %s AND used_at IS NULL \"", "WHERE approval_id = %s \""),
    ("gate_skips_signature", "An approval with a forged signature is accepted by the gate",
     "approvals.py", "    return (approval.approver_id, approval.initiator_id) if ok else None",
     "    return (approval.approver_id, approval.initiator_id)"),
    ("gate_skips_velocity", "The hourly money limit for the bot is not checked",
     "policy_gate.py", "within_budget = await _debit_autonomous_buckets(conn, agent_id, user_id, amount_cents)", "within_budget = True"),
    ("gate_forgets_past_refunds", "Earlier refunds on an invoice are not subtracted from what is left",
     "policy_gate.py", "return True, max(0, int(inv[1]) - await ledger.used_on_invoice(conn, invoice_id)), inv[3]",
     "return True, int(inv[1]), inv[3]"),
    ("rule_denies_exact_balance", "A refund of exactly the amount left on the invoice is refused",
     "policy_spec.py", "if facts.amount_cents > facts.remaining_invoice_cents:", "if facts.amount_cents >= facts.remaining_invoice_cents:"),
    ("rule_skips_initiator", "The rule function forgets to check that the user may start refunds",
     "policy_spec.py", '    if not facts.user_is_initiator:\n        return False, "initiator_revoked"\n', ""),
    ("audit_no_lock", "Two audit entries can be written at the same moment",
     "audit_ledger.py", '    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_GLOBAL_LOCK,))', "    pass"),
    ("verify_skips_signature", "The audit check does not look at signatures",
     "audit_ledger.py", '            if not verify_both(keys, entry_hash.encode("utf-8"), sig_hex, pq_sig_hex):', "            if False:"),
    ("verify_skips_hash", "The audit check does not notice a changed entry",
     "audit_ledger.py", "            if _compute_entry_hash(stream_id, int(stream_seq), prev_hash, event_type, payload_json) != entry_hash:",
     "            if False:"),
    ("fga_skips_documents", "Document permissions are not checked at all",
     "openfga_client.py", "            if u_ok and a_ok:", "            if True:"),
    ("fga_fails_open", "When the permission service is down, everything is allowed",
     "openfga_client.py", '            raise AuthzUnavailableError(f"OpenFGA fail-closed on {path}: {exc}") from exc',
     '            return {"allowed": True, "objects": [], "result": {}}'),
    ("agent_no_quarantine", "The answer may still quote evidence that was taken away",
     "agent_graph.py", "quarantined = len(safe_ids) < len(proposed_ids)", "quarantined = False"),
    ("agent_saves_secret_text", "Secret document text is saved in the agent's memory",
     "agent_graph.py", 'return {"proposed_doc_ids": used_ids, "proposal_action": prop.action,',
     'return {"proposed_doc_ids": used_ids, "final_response": json.dumps(transient_docs), "proposal_action": prop.action,'),
    ("request_key_ignores_request", "All refunds of one dispute share one key again",
     "policy_gate.py", 'hashlib.sha256(f"{dispute_id}:{request_id}".encode("utf-8"))', 'hashlib.sha256(f"{dispute_id}".encode("utf-8"))'),
    ("approval_not_bound_to_request", "An approval for one ticket covers another ticket",
     "approvals.py", "    if (approval.dispute_id, approval.invoice_id, approval.request_id, approval.amount_cents) != (\n            dispute_id, invoice_id, request_id, amount_cents):",
     "    if (approval.dispute_id, approval.invoice_id, approval.amount_cents) != (\n            dispute_id, invoice_id, amount_cents):"),
    ("approval_window_unchecked", "An approval may be made to last forever",
     "approvals.py", "    if not now < approval.expires_epoch <= now + MAX_APPROVAL_SECONDS:", "    if False:"),
    ("receipt_ignored", "A receipt does not reveal deleted audit entries",
     "audit_ledger.py", "if len(kept) < seq or kept[seq - 1][5] != entry_hash:", "if False:"),
    ("budget_not_given_back", "A refused refund keeps using up the hourly budget",
     "outbox_relay.py", "            if _autonomous(row):\n                await credit_autonomous_buckets(",
     "            if False:\n                await credit_autonomous_buckets("),
    ("lost_answer_called_failed", "A refund without an answer is called failed again",
     "outbox_relay.py", 'return await _park_for_a_person(pool, row, fence, f"max_attempts: {exc!r}")',
     'return await _give_up(pool, row, fence, f"max_attempts: {exc!r}", {})'),
    ("ticket_text_saved", "The customer's words are saved in the agent's memory again",
     "agent_graph.py", '        return {"candidate_doc_ids": doc_ids}',
     '        return {"candidate_doc_ids": doc_ids, "final_response": await ticket_text(pool, state["ticket_id"])}'),
    ("amount_rule_skipped", "A refund amount the customer never wrote is paid without a person",
     "policy_spec.py", "    return (facts.amount_cents > AUTO_APPROVE_CAP_CENTS or not facts.amount_written_in_ticket\n",
     "    return (facts.amount_cents > AUTO_APPROVE_CAP_CENTS\n"),
    ("dollars_read_as_cents", "The model's dollars are read as cents again",
     "agent_graph.py", 'cents = int(Decimal(str(self.amount_dollars)).quantize(Decimal("0.01")) * 100)', "cents = int(self.amount_dollars)"),
    # ---- v6: one planted bug for each new protection ----
    ("vault_skips_hour_limit", "The vault forgets its $1,500-an-hour limit",
     "vault_service/app.py", "    if int(hour) + req.amount_cents > HOUR_LIMIT_CENTS:", "    if False:"),
    ("vault_skips_signatures", "The vault accepts an approval without checking its signature",
     "vault_service/app.py", "        if key is None or not signature_ok(key, a, r[8], r[9], previous_sign_count=max(0, int(r[10] or 0) - 1))[0]:",
     "        if key is None:"),
    ("vault_allows_self_approval", "The vault lets the person who started a refund approve it",
     "people/approval_core.py", '    if initiator_id in approvers:\n        return False, "approver_is_initiator"\n', ""),
    ("vault_one_signature_is_enough", "The vault pays above $1,500 with one manager's signature",
     "people/approval_core.py", "    if amount_cents > TWO_PERSON_THRESHOLD_CENTS and len(approvers) < 2:", "    if False:"),
    ("bank_skips_slip", "The bank pays without a valid permission slip",
     "billing_service/app.py", "    if not ok:\n        with pool.connection() as conn:\n            with conn.transaction():\n                _telemetry(conn, idempotency_key, \"POST\", 403)",
     "    if False:\n        with pool.connection() as conn:\n            with conn.transaction():\n                _telemetry(conn, idempotency_key, \"POST\", 403)"),
    ("bank_ignores_charge_cap", "The bank refunds more than the charge",
     "billing_service/app.py", "                if refunded + req.amount_cents > charge[\"amount_cents\"]:", "                if False:"),
    ("bank_refunds_during_chargeback", "The bank refunds a charge while a chargeback is in progress",
     "billing_service/app.py", "                if conn.execute(\"SELECT 1 FROM billing.disputes WHERE charge_id = %s AND state = 'OPEN'\",",
     "                if False and conn.execute(\"SELECT 1 FROM billing.disputes WHERE charge_id = %s AND state = 'OPEN'\","),
    ("slip_expiry_unchecked", "An expired permission slip is accepted",
     "money/slips.py", "    if not slip.issued_at - 300 <= now <= slip.expires_at:", "    if False:"),
    ("kms_releases_to_anyone", "The key service releases the vault's key to changed code",
     "kms_service/app.py", "    if not EXPECTED or got != EXPECTED:", "    if False:"),
    ("witness_skips_consistency", "The witness co-signs a checkpoint that rewrites history",
     "witness_service/app.py", "        if size < stored_size or (stored_size and not verify_consistency(stored_size, size, stored_root, root, proof)):",
     "        if size < stored_size:"),
    ("merkle_leaves_from_stored_hash", "Checkpoints hash the stored entry hashes instead of the entries",
     "audit_ledger.py", "    return [bytes.fromhex(_compute_entry_hash(r[0], int(r[1]), r[2], r[3], r[4])) for r in rows]",
     "    return [bytes.fromhex(_compute_entry_hash(r[0], int(r[1]), r[2], r[3], \"{}\")) for r in rows]"),
    ("witness_cosig_unchecked", "A stored witness co-signature is not checked",
     "audit_ledger.py", "    if row is not None:\n        try:\n            Ed25519PublicKey", "    if False:\n        try:\n            Ed25519PublicKey"),
    ("maker_checker_skipped", "A manager may approve a refund they started",
     "approvals.py", "    if approval.approver_id == approval.initiator_id:", "    if False:"),
    ("manager_limit_ignored", "Managers' money limits are not checked",
     "approvals.py", '                                  context={"amount_cents": amount_cents})', '                                  context={"amount_cents": 0})'),
    ("second_signature_ignored", "Above $1,500 one manager's signature is enough for the gate",
     "policy_gate.py", '                                       "has_valid_second_approval": used_second})',
     '                                       "has_valid_second_approval": True})'),
    ("passkey_counter_unchecked", "A copied passkey (its counter going back) is accepted",
     "people/webauthn.py", "    if (count or previous_sign_count) and count <= previous_sign_count:", "    if False:"),
    ("passkey_origin_unchecked", "A passkey answer made for another website is accepted",
     "people/webauthn.py", '    if client.get("origin") not in ALLOWED_ORIGINS:', "    if False:"),
    ("drill_counts_as_approval", "A fire drill approval is treated as a real approval",
     "approvals.py", "            if request is not None and request[2]:", "            if False:"),
    ("assignment_ignored", "Any manager may sign, not only the ones assigned",
     "approvals.py", "            if request is not None and approval.approver_id not in request[1]:", "            if False:"),
    ("ledger_never_posts", "A paid refund's hold is never booked as paid",
     "outbox_relay.py", "                if status == \"COMMITTED\":\n                    await ledger.post(", "                if False:\n                    await ledger.post("),
    ("events_not_deduplicated", "A bank event delivered twice is processed twice",
     "money/bank_events.py", "                if fresh is None:", "                if False:"),
    ("events_out_of_order", "An older bank event overwrites a newer one",
     "money/bank_events.py", "                if last is not None and int(ev[\"object_seq\"]) <= int(last[0]):", "                if False:"),
    ("no_room_for_bank_refunds", "A refund the bank already made does not cancel the agent's unpaid one",
     "money/bank_events.py", "        if await ledger.used_on_invoice(conn, invoice_id) + amount_cents <= limit:", "        if True:"),
    ("reconcile_trusts_itself", "Reconciliation calls a refund paid without asking the bank",
     "money/reconcile.py", "                elif status in (\"NEEDS_HUMAN\", \"BANK_PENDING\") and b is not None and b[\"state\"] == \"succeeded\":",
     "                elif status in (\"NEEDS_HUMAN\", \"BANK_PENDING\"):"),
    ("gate_ignores_bank_disputes", "The gate refunds while the card's bank handles a dispute",
     "policy_spec.py", '    if not facts.no_open_bank_dispute:\n        return False, "open_bank_dispute"\n', ""),
    ("over_ask_rule_skipped", "A ticket asking for more than the bill is paid without a person",
     "policy_spec.py", "            or facts.ticket_asks_more_than_bill or not facts.brake_released)",
     "            or not facts.brake_released)"),
    ("brake_never_trips", "The brake never engages",
     "money/brake.py", "    if spend >= TRIPWIRE_CENTS:", "    if False:"),
    ("brake_ignored", "Refunds go on without a person while the brake is on",
     "policy_spec.py", "            or facts.ticket_asks_more_than_bill or not facts.brake_released)",
     "            or facts.ticket_asks_more_than_bill)"),
    ("bulk_mandate_reusable", "A bulk mandate pays the same invoice twice",
     "policy_gate.py", "                             \"ON CONFLICT DO NOTHING RETURNING mandate_id\", (mandate_id, invoice_id))\n    return await cur.fetchone() is not None",
     "                             \"ON CONFLICT DO NOTHING RETURNING mandate_id\", (mandate_id, invoice_id))\n    return True"),
    ("card_numbers_kept", "Card numbers are stored and shown to the AI again",
     "intake/redact.py", "        if 13 <= len(digits) <= 19 and luhn_ok(digits):", "        if False:"),
    ("names_shown_to_ai", "Customers' names reach the AI again",
     "intake/store.py", '    return strip_names(text)', '    return text'),
    ("forgetting_keeps_the_key", "Forgetting a customer does not delete their key",
     "trust/shred.py", '    cur = privacy_conn.execute("DELETE FROM agent.subject_keys WHERE customer_ref = %s", (customer_ref,))',
     '    cur = privacy_conn.execute("SELECT 1 FROM agent.subject_keys WHERE customer_ref = %s", (customer_ref,))'),
    ("menu_offers_tricks", "Amounts bigger than the bill appear on the AI's menu",
     "ai/menu.py", "if 0 < a <= remaining_cents][::-1]", "if 0 < a][::-1]"),
    ("unsure_ai_pays", "A refund the AI is unsure about is paid without a person",
     "agent_graph.py", "            elif min_confidence is not None and choice.model != RULES_ONLY and (",
     "            elif False and ("),
    ("two_keys_one_key", "One model's answer is enough under two keys",
     "ai/models.py", "        a = await self.first.choose(messages, options)\n        b = await self.second.choose(messages, options)\n",
     "        a = await self.first.choose(messages, options)\n        b = a\n"),
    ("breaker_never_opens", "A failing model is asked again and again",
     "ai/models.py", "        if not self.breaker.is_open():", "        if True:"),
    ("shadow_mode_pays", "Shadow mode pays refunds",
     "agent_graph.py", '            if mode in ("shadow", "mystery"):', "            if False:"),
    ("flood_guard_off", "A burst of tickets from one customer is paid automatically",
     "intake/flood.py", "    if mine > PER_CUSTOMER_PER_DAY:", "    if False:"),
    ("mandate_signature_skipped", "A refund mandate with a forged signature is accepted",
     "standards/refund_mandate.py", "        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key_hex)).verify(bytes.fromhex(signature_hex),\n                                                                                  mandate.canonical())",
     "        pass"),
    ("photo_reuse_missed", "The same photo used for two claims is not noticed",
     "intake/photos.py", "MATCH_BITS = 10", "MATCH_BITS = -1"),
    ("evidence_ignores_age", "Compelling Evidence uses purchases that are too recent",
     "money/evidence.py", "        if not 120 <= age <= 365 or prior.get(\"disputed\") or prior.get(\"fraud_reported\"):",
     "        if prior.get(\"disputed\") or prior.get(\"fraud_reported\"):"),
    ("regz_wrong_cycles", "Regulation Z resolution counts the cycle the notice arrived in",
     "ops/regz.py", "    needed = 1 if starts_a_cycle else 2", "    needed = 1"),
    ("english_rules_drift", "The plain-English rules lose a rule the code still has",
     "docs/rules.en.txt", "Refuse unless the card's bank has no open dispute. (open_bank_dispute)\n", ""),
    ("stripe_signature_skipped", "A Stripe webhook with a wrong signature is accepted",
     "money/stripe_adapter.py", "    if not any(hmac.compare_digest(expected, s) for s in signatures):", "    if False:"),
    ("model_signature_skipped", "A changed model file is trusted",
     "ops/signed_models.py", "        model_signing.verifying.Config().use_elliptic_key_verifier(public_key=public_key).verify(model, signature)",
     "        pass"),
    # ---- added in the last v6 round ----
    ("agent_keeps_old_run_state", "A new message on a case inherits the last run's approval and outcome",
     "agent_graph.py", "        return fresh\n", "        return {}\n"),
    ("decision_log_wrong_route", "The decision log calls a manager-signed refund automatic",
     "agent_graph.py", '            route = ("manager" if state.get("approval_id") else "paid") if paid else "person"',
     '            route = "paid" if paid else "person"'),
    ("lessons_skip_the_trial", "A lesson reaches the AI before it wins its trial",
     "people/lessons.py", "\"SELECT summary FROM agent.lessons WHERE status = 'in_use' ORDER BY decided_at DESC, created_at DESC \"",
     "\"SELECT summary FROM agent.lessons ORDER BY created_at DESC \""),
    ("lesson_trial_ignores_money", "A lesson that loses more money still wins its trial",
     "people/lessons.py", '    return challenger["right"] > champion["right"] and challenger["lost"] <= champion["lost"]',
     '    return challenger["right"] > champion["right"]'),
    ("replay_misses_changes", "Replaying yesterday misses a different amount on the same route",
     "ops/replay.py", "        if (new_route, new_amount) == (live_route, live_amount):", "        if new_route == live_route:"),
    ("control_room_hides_the_queue", "The control room says nothing needs a person while cases wait",
     "ops/control_room.py", '    waiting = sum(int(n) for _, n, _ in d["queue"])', "    waiting = 0"),
    ("referee_never_asks_a_manager", "The experiments' referee pays what the gate would send to a manager",
     "exam/referee.py", '    if needs_a_person(facts):\n        return "manager"\n', ""),
    # ---- added with test 70, after the first v6 run missed two bugs in the vault's own signer rules ----
    ("vault_same_manager_twice", "The vault counts one manager twice as two people",
     "people/approval_core.py", "    if len(set(approvers)) != len(approvers):", "    if False:"),
    ("vault_ignores_manager_limits", "The vault lets a manager sign above their own limit",
     "people/approval_core.py", "    if any(limits.get(a, -1) < amount_cents for a in approvers):", "    if False:"),
    # ---- after the re-review: the parts that were built smaller than the idea list said ----
    ("model_swap_not_noticed", "A model file swapped after its signature was checked is used anyway",
     "ops/model_files.py", "        if _stamp(self.path) != self.stamp:", "        if False:"),
    ("price_boost_backwards", "Items where saying no is cheaper are moved up the queue, not those where paying is",
     "people/review_queue.py", 'if facts["price_of_no"]["cheaper"] == "pay":', 'if facts["price_of_no"]["cheaper"] != "pay":'),
    ("ce3_never_gathered", "The CE 3.0 packet is not gathered when a fraud dispute arrives",
     "money/bank_events.py", 'CE3_REASON_CODES = {"10.4"}', 'CE3_REASON_CODES = {"10.5"}'),
    ("alerts_repeat", "The same complaint cluster raises a new engineering alert every hour",
     "money/incidents.py", "        same = next((a for a in open_alerts if len(members & a[1]) * 2 >= len(a[1])), None)",
     "        same = None"),
    ("pair_watch_blind_to_customers", "An approver who keeps paying the same customer is not flagged",
     "people/oversight.py", '            "SELECT i.customer_ref, a.approver_id FROM agent.approvals a JOIN agent.invoices i USING (invoice_id)")).fetchall()',
     '            "SELECT a.approval_id, a.approver_id FROM agent.approvals a JOIN agent.invoices i USING (invoice_id)")).fetchall()'),
    ("daily_job_runs_hourly", "A daily job runs again every hour",
     "ops/scheduler.py", "    return now >= today_slot > last_finished and now - last_finished >= job.every - DAY",
     "    return now - last_finished >= HOUR"),
    ("question_accepts_two_amounts", "A reply naming two amounts is taken as a choice",
     "intake/questions.py", 'verdict, chosen = ("chose_amount", named.pop()) if len(named) == 1 else ("unclear", None)',
     'verdict, chosen = ("chose_amount", named.pop()) if named else ("unclear", None)'),
    ("photo_challenge_skips_validation", "A fresh photo edited after it was signed still clears the challenge",
     "intake/photos.py", '    if store.get("validation_state") != "Valid":\n        return None\n    active', "    active"),
    ("rules_only_no_cap", "The rules-only path pays above $50 while the AI is down",
     "ai/rules_only.py", " or amount > MAX_CENTS:", ":"),
    ("unplug_ignored", "The unplug switch is ignored: the AI keeps deciding",
     "agent_graph.py", "                if await ai_unplugged(pool):", "                if False:"),
    ("slip_block_may_widen", "A later narrowing block may give back time an earlier one took away",
     "money/slips.py", '        if int(b["not_after"]) > limit:\n            return "slip_block_widens"\n', ""),
    ("drafted_rule_may_loosen", "A drafted rule that allows what is refused today can be signed",
     "ops/rule_drafting.py", '    if loosened:\n        problems.append(', '    if False:\n        problems.append('),
    ("doubt_words_ignored", "A ticket that hints not all is owed is still paid automatically",
     "agent_graph.py", "                if hint:  # the ticket itself hints", "                if False:  # the ticket itself hints"),
    ("retraining_never_asked", "Model risk is never asked to retrain, however many cases people decided",
     "ops/scheduler.py", "            if decided >= min_new:", "            if False:"),
    ("signed_cap_not_checked", "A rule set whose signature fails still tightens the cap",
     "ops/rule_drafting.py", "    except (InvalidSignature, ValueError, KeyError):\n        return None\n    return min(",
     "    except (InvalidSignature, ValueError, KeyError):\n        pass\n    return min("),
]

# Which services run which files. A planted bug in one of them needs that service restarted; one in the vault's own
# code also needs a fresh measurement, or the key service would refuse the changed vault and every test would fail
# for that reason instead of for the bug.
SERVICES = {
    "billing_service/": ["billing"], "money/slips.py": ["billing", "vault"], "trust/pq.py": ["billing", "vault", "witness"],
    "vault_service/": ["vault"], "people/approval_core.py": ["vault"], "people/webauthn.py": ["vault"],
    "kms_service/": ["kms"], "witness_service/": ["witness"], "trust/merkle.py": ["witness"],
}
MEASURED = ("vault_service/", "people/approval_core.py", "people/webauthn.py", "money/slips.py", "trust/pq.py",
            "trust/attest.py")


def restart_for(file: str) -> None:
    names = sorted({n for prefix, ns in SERVICES.items() if file.startswith(prefix) for n in ns})
    if not names:
        return
    if file.startswith(MEASURED):
        subprocess.run([PY, "tools/gen_test_keys.py"], cwd=ROOT, capture_output=True, check=True)  # noqa: S603 - fixed command
        names = sorted(set(names) | {"kms", "vault"})
    subprocess.run([*COMPOSE, "up", "-d", "--force-recreate", *names], cwd=ROOT, capture_output=True, check=True)  # noqa: S603 - fixed command
    for port, path in ((9000, "/health"), (9100, "/health"), (9200, "/health"), (9300, "/health")):
        for _ in range(120):
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                             headers={"Authorization": "Bearer sk_test_aegis_merchant_demo"})
                body = urllib.request.urlopen(req, timeout=1).read()  # noqa: S310  # nosec B310 - a fixed local address
                if port != 9100 or b'"has_key":true' in body:
                    break
            except Exception:  # noqa: S110 - not up yet: wait and ask again
                pass
            time.sleep(0.25)


# Fast files first, so a caught bug is caught in seconds; the recorded-AI exams and the proofs run last.
ORDER = ["tests/test_chaos.py", "tests/test_v6_trust.py", "tests/test_v6_money.py", "tests/test_v6_agent.py",
         "tests/test_v6_ops.py", "tests/test_v6_proofs.py", "tests/test_exam.py", "tests/test_v6_exam.py",
         "tests/test_dst_real.py", "tests/test_flood_measure.py", "tests/test_control_room_demo.py"]  # the last three
# run only when asked (an environment variable): they are measurements and a demo page, not checks


def suite() -> tuple[bool, str]:
    env = {**os.environ, "NO_PROXY": "localhost,127.0.0.1", "no_proxy": "localhost,127.0.0.1"}  # never via a proxy
    assert sorted(ORDER) == sorted(str(p.relative_to(ROOT)) for p in (ROOT / "tests").glob("test_*.py")), \
        "a test file is missing from ORDER"
    try:
        r = subprocess.run([PY, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *ORDER], cwd=ROOT, env=env,  # noqa: S603 - fixed command
                           capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        return False, "hung for 30 minutes"
    failed = [ln.split(" ")[1] for ln in r.stdout.splitlines() if ln.startswith(("FAILED", "ERROR"))]
    return r.returncode == 0, (failed[0].split("::")[-1] if failed else r.stdout.strip().splitlines()[-1])


def main() -> None:
    out, names = Path(sys.argv[1]), set(sys.argv[2:])
    ok, why = suite()
    assert ok, f"the suite must pass before planting bugs: {why}"
    results = []
    for name, meaning, file, before, after in BUGS:
        if names and name not in names:
            continue
        path = ROOT / file
        text = path.read_text(encoding="utf-8")
        assert text.count(before) == 1, (name, text.count(before))
        path.write_text(text.replace(before, after), encoding="utf-8")
        try:
            restart_for(file)
            started = time.time()
            passed, why = suite()
        finally:
            path.write_text(text, encoding="utf-8")
            restart_for(file)
        results.append({"bug": name, "meaning": meaning, "caught": not passed, "by": why if not passed else None,
                        "seconds": round(time.time() - started, 1)})
        print(f"{'CAUGHT ' if not passed else 'MISSED '} {name:28} {why if not passed else ''}", flush=True)
    out.write_text(json.dumps(results, indent=1) + "\n", encoding="utf-8")
    print(f"{sum(r['caught'] for r in results)} of {len(results)} planted bugs caught")


if __name__ == "__main__":
    main()
