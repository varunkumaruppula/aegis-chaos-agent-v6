"""What a manager's approval says, and how anyone checks it. Shared by the app and the vault.

v6 changes (idea 4): the signed text names the person who started the refund, so neither the app nor the vault
has to trust the app about who that was when they check that the approver is someone else (maker-checker).
An approval is signed either with an Ed25519 device key or with a passkey (people/webauthn.py).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from people.webauthn import Assertion, sign_count_of, verify_assertion

MAX_APPROVAL_SECONDS = 900
AUTO_APPROVE_CAP_CENTS = 50_000
TWO_PERSON_THRESHOLD_CENTS = 150_000  # above this, two different managers must sign


@dataclass(frozen=True)
class Approval:
    approval_id: str
    dispute_id: str
    invoice_id: str
    request_id: str
    amount_cents: int
    approver_id: str
    expires_epoch: int
    initiator_id: str = "alice"

    def message(self) -> bytes:
        """The exact bytes the approver signs. JSON, so no field can run into the next one."""
        fields = ["aegis-approval-v2", self.approval_id, self.dispute_id, self.invoice_id, self.request_id,
                  self.amount_cents, self.approver_id, self.initiator_id, self.expires_epoch]
        return json.dumps(fields, separators=(",", ":")).encode("utf-8")

    def challenge(self) -> bytes:
        """For a passkey: the challenge is the hash of the approval, so the phone signs this exact approval."""
        return hashlib.sha256(self.message()).digest()


@dataclass(frozen=True)
class ApproverKey:
    approver_id: str
    key_type: str          # "ed25519" | "webauthn-es256"
    public_key_hex: str
    rp_id: str | None
    limit_cents: int


def signature_ok(key: ApproverKey, approval: Approval, signature_hex: str, webauthn_json: str | None,
                 previous_sign_count: int = 0) -> tuple[bool, str, int]:
    """(ok, reason, passkey counter). For an Ed25519 key the counter is 0."""
    if key.approver_id != approval.approver_id:
        return False, "key_of_someone_else", 0
    if key.key_type == "ed25519":
        try:
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(key.public_key_hex)).verify(
                bytes.fromhex(signature_hex), approval.message())
        except (InvalidSignature, ValueError):
            return False, "bad_signature", 0
        return True, "ok", 0
    if key.key_type == "webauthn-es256" and webauthn_json and key.rp_id:
        try:
            assertion = Assertion.from_json(webauthn_json)
        except (ValueError, KeyError):
            return False, "bad_passkey_answer", 0
        ok, why = verify_assertion(key.public_key_hex, key.rp_id, approval.challenge(), assertion,
                                   previous_sign_count=previous_sign_count)
        return ok, why, sign_count_of(assertion)
    return False, "unknown_key_type", 0


def people_check(approvals: list[Approval], *, initiator_id: str, amount_cents: int,
                 limits: dict[str, int]) -> tuple[bool, str]:
    """The rules about who signed, used by the vault on its own. The gate checks the same through policy_spec."""
    if not approvals:
        return False, "missing_or_invalid_approval"
    approvers = [a.approver_id for a in approvals]
    if any(a.initiator_id != initiator_id for a in approvals):
        return False, "approval_names_another_initiator"
    if initiator_id in approvers:
        return False, "approver_is_initiator"
    if len(set(approvers)) != len(approvers):
        return False, "same_approver_twice"
    if any(limits.get(a, -1) < amount_cents for a in approvers):
        return False, "approver_over_limit"
    if amount_cents > TWO_PERSON_THRESHOLD_CENTS and len(approvers) < 2:
        return False, "second_approval_missing"
    return True, "ok"
