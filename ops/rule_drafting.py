"""Rules drafted by an AI from free English, checked, reported and signed by a person (idea 24, the missing half).

A manager writes what they want in their own words ("from January, refunds above $250 need a manager"). Then:

1. draft(): an AI rewrites the current rules (docs/rules.en.txt) with that change. It may only write sentences in
   the fixed patterns of ops/rules_en.py; anything else is rejected, so a vague or tricked draft cannot pass.
2. review(): the checker reads the draft exactly, compares it with the current rules on all 163,840 boundary
   cases (the change report), and applies three guards that no sign-off can override:
   - no "refuse" rule of the current rules may disappear (those are the hard floors: open dispute, brake, ...);
   - the auto-pay cap and the two-person threshold may only go down, never above the code's own limits;
   - no case that is refused today may become allowed (except a refund the autonomous budget refused, which
     then needs a person's signature): this path can only tighten.
3. sign_off(): a manager signs the exact text and its report on their own device (Ed25519). The model risk role
   records it; the signature is checked again every time the rule set is read.
4. Live effect: the gate's early check (policy_gate.evaluate_refund_preflight) reads the newest signed cap and
   sends refunds above it to a manager. The code's own limits, the proven rule and the vault stay as the floor.

Loosening a rule is not possible here: it needs a code change, its review and the vault's own limits.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from ops.rules_en import cases, compile_rules, current_text, describe, parse
from policy_spec import AUTO_APPROVE_CAP_CENTS, TWO_PERSON_THRESHOLD_CENTS

DRAFT_SYSTEM = (
    "You edit a refund rule book. You get the current rules and a change a manager asked for. Write the whole rule "
    "book again with that change made, and nothing else changed. Every line must keep exactly the same sentence "
    "patterns as the current rules, including the reason codes in brackets. Write only the rules: no comments, no "
    "explanations, no markdown. If the change cannot be written with these sentence patterns, write exactly: CANNOT")


@dataclass
class Review:
    ok: bool
    problems: list[str] = field(default_factory=list)
    report: dict = field(default_factory=dict)
    auto_cap_cents: int = AUTO_APPROVE_CAP_CENTS


def draft(write: Callable[[str, str], str], request: str, current: str | None = None) -> str:
    """write(system, user) -> text: any model (exam/inprocess.Local.write). Returns the draft, cleaned of fences."""
    current = current or current_text()
    rules_only = "\n".join(ln for ln in current.splitlines() if ln.strip() and not ln.startswith("#"))
    text = write(DRAFT_SYSTEM, f"Current rules:\n{rules_only}\n\nChange asked for: {request}")
    text = re.sub(r"^```[a-z]*\s*|\s*```$", "", text.strip())
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()


def _caps(rules) -> tuple[int, int]:
    auto = min([r.cents for r in rules if r.kind == "person_above"] or [AUTO_APPROVE_CAP_CENTS])
    two = min([r.cents for r in rules if r.kind == "two_above"] or [TWO_PERSON_THRESHOLD_CENTS])
    return auto, two


def review(proposed: str, current: str | None = None) -> Review:
    current = current or current_text()
    if proposed.strip() == "CANNOT":
        return Review(False, ["the AI said the change cannot be written with the rule patterns"])
    try:
        new_rules, old_rules = parse(proposed), parse(current)
    except (ValueError, KeyError) as exc:
        return Review(False, [f"not in the rule patterns: {exc}"])
    problems = []
    kept = {(r.kind, r.fact, r.code) for r in new_rules}
    for r in old_rules:
        if r.kind in ("refuse_unless", "refuse_amount", "signed_unless", "auto_unless") and (r.kind, r.fact, r.code) not in kept:
            problems.append(f"removes a hard rule: {r.kind} {r.fact} ({r.code})")
    auto, two = _caps(new_rules)
    if auto > AUTO_APPROVE_CAP_CENTS:
        problems.append(f"raises the auto-pay cap to ${auto / 100:,.0f}, above the code's ${AUTO_APPROVE_CAP_CENTS / 100:,.0f}")
    if two > TWO_PERSON_THRESHOLD_CENTS:
        problems.append(f"raises the two-person threshold to ${two / 100:,.0f}")
    old, new = compile_rules(old_rules), compile_rules(new_rules)
    changed = loosened = to_person = 0
    examples: list[str] = []
    for f in cases():
        a, b = old(f), new(f)
        if a == b:
            continue
        changed += 1
        # Newly allowed counts as loosening, except one case: a refund the autonomous hourly budget refused, which
        # now needs a person's signature and is allowed only with it. That is more oversight, not less.
        if b[0] and not a[0] and not (a[1] == "velocity_cap_exceeded" and b[1] != "autonomous_sub_cap"):
            loosened += 1
            if len(examples) < 2:
                examples.append("now ALLOWED: " + describe(f))
        if a == (True, "autonomous_sub_cap") and b[0] is False and b[1] == "missing_or_invalid_approval":
            to_person += 1
    if loosened:
        problems.append(f"{loosened} cases that are refused today would be allowed: this path can only tighten")
    report = {"cases": 163_840, "decisions_that_change": changed, "newly_allowed": loosened,
              "newly_need_a_person": to_person, "auto_cap_cents": auto, "two_person_cents": two, "examples": examples}
    return Review(not problems, problems, report, auto)


def sign_off_message(version: int, text: str, review_report: dict, approver_id: str) -> bytes:
    return json.dumps({"v": "aegis-rules-1", "version": version, "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
                       "auto_cap_cents": review_report["auto_cap_cents"], "report": review_report,
                       "approver_id": approver_id}, sort_keys=True, separators=(",", ":")).encode()


def record_sign_off(model_risk_conn, *, text: str, approver_id: str, signature_hex: str) -> int:
    """Stores a signed rule set (sync connection as model_risk). Refuses a failing review or a bad signature."""
    result = review(text)
    if not result.ok:
        raise ValueError("cannot be signed: " + "; ".join(result.problems))
    with model_risk_conn.transaction():
        version = model_risk_conn.execute("SELECT COALESCE(max(version), 0) + 1 FROM agent.rule_sets").fetchone()[0]
        key = model_risk_conn.execute("SELECT public_key_hex FROM agent.approver_keys WHERE approver_id = %s AND "
                                      "revoked_at IS NULL", (approver_id,)).fetchone()
        if key is None:
            raise ValueError(f"{approver_id} has no active key")
        try:
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(key[0])).verify(
                bytes.fromhex(signature_hex), sign_off_message(version, text, result.report, approver_id))
        except (InvalidSignature, ValueError) as exc:
            raise ValueError("the sign-off signature is not this manager's") from exc
        model_risk_conn.execute("INSERT INTO agent.rule_sets (version, rules_json, approved_by, signature_hex) "
                                "VALUES (%s, %s, %s, %s)", (version, json.dumps({"text": text, "report": result.report}),
                                                            approver_id, signature_hex))
    return version


async def signed_auto_cap(conn) -> int | None:
    """The newest signed cap, checked again here; None if there is none or its signature does not check."""
    row = await (await conn.execute(
        "SELECT r.version, r.rules_json, r.approved_by, r.signature_hex, k.public_key_hex FROM agent.rule_sets r "
        "JOIN agent.approver_keys k ON k.approver_id = r.approved_by ORDER BY r.version DESC LIMIT 1")).fetchone()
    if row is None:
        return None
    version, rules_json, approver, sig, pub = row
    body = json.loads(rules_json)
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(pub)).verify(
            bytes.fromhex(sig), sign_off_message(version, body["text"], body["report"], approver))
    except (InvalidSignature, ValueError, KeyError):
        return None
    return min(int(body["report"]["auto_cap_cents"]), AUTO_APPROVE_CAP_CENTS)
