"""Permission slips (idea 12): the bank pays only with a slip signed by the vault.

A slip names one refund exactly: its request key, dispute, invoice, amount, and whether a person approved it.
The vault signs it twice (Ed25519 and ML-DSA-65). The bank checks both signatures against keys its own
administrator pinned, and checks that the slip matches the request word for word. Whoever controls the agent's
app or its database still cannot make a slip: the signing key lives only in the vault.

Narrowing (idea 12, like Biscuit tokens): a slip can be bound to a holder, the payment relay, by its public key.
Such a slip is not enough on its own: the holder adds a block, signed with its private key, that only narrows
it: a shorter life (at most 15 minutes ahead) and one channel. Each block names the one before it by hash, can
never extend what came before, and the bank checks every block. So a slip read from the database, where the
relay stores it, is useless at the bank without the relay's key, and a narrowed copy expires within minutes.
"""
from __future__ import annotations

import base64
import hashlib
import json
import time
from dataclasses import asdict, dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from trust.pq import HybridSigner, PublicKeys, verify_both

SLIP_VERSION = "aegis-slip-2"
SLIP_TTL_SECONDS = 7 * 24 * 3600
MAX_NARROWED_SECONDS = 15 * 60
BLOCK_VERSION = "aegis-slip-block-1"


@dataclass(frozen=True)
class Slip:
    slip_id: str
    idempotency_key: str
    dispute_id: str
    invoice_id: str
    amount_cents: int
    autonomous: bool
    approval_ids: tuple[str, ...]
    issued_at: int
    expires_at: int
    holder_pub_hex: str = ""  # set: only valid with a narrowing block signed by this key
    v: str = SLIP_VERSION

    def canonical(self) -> bytes:
        d = asdict(self)
        d["approval_ids"] = list(self.approval_ids)
        return json.dumps(d, sort_keys=True, separators=(",", ":")).encode()

    @classmethod
    def parse(cls, raw: bytes) -> Slip:
        d = json.loads(raw)
        if d.get("v") != SLIP_VERSION:
            raise ValueError("unknown slip version")
        d["approval_ids"] = tuple(d["approval_ids"])
        slip = cls(**d)
        if slip.canonical() != raw:
            raise ValueError("slip is not in canonical form")
        return slip


@dataclass(frozen=True)
class SignedSlip:
    slip_b64: str
    sig_hex: str
    pq_sig_hex: str

    @property
    def slip(self) -> Slip:
        return Slip.parse(base64.urlsafe_b64decode(self.slip_b64))


def sign_slip(signer: HybridSigner, slip: Slip) -> SignedSlip:
    raw = slip.canonical()
    sig, pq = signer.sign(raw)
    return SignedSlip(base64.urlsafe_b64encode(raw).decode(), sig, pq)


def new_slip(*, slip_id: str, idempotency_key: str, dispute_id: str, invoice_id: str, amount_cents: int,
             autonomous: bool, approval_ids: list[str], now: int | None = None, holder_pub_hex: str = "") -> Slip:
    now = int(time.time()) if now is None else now
    return Slip(slip_id, idempotency_key, dispute_id, invoice_id, amount_cents, autonomous,
                tuple(approval_ids), now, now + SLIP_TTL_SECONDS, holder_pub_hex)


def public_hex(key: Ed25519PrivateKey) -> str:
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def narrow(signed: SignedSlip, holder: Ed25519PrivateKey, *, not_after: int, channel: str = "api",
           blocks: list[dict] | None = None) -> list[dict]:
    """Adds one block to the slip's chain: valid only until `not_after`, only through `channel`."""
    blocks = list(blocks or [])
    parent = base64.urlsafe_b64decode(blocks[-1]["block_b64"]) if blocks else base64.urlsafe_b64decode(signed.slip_b64)
    raw = json.dumps({"v": BLOCK_VERSION, "parent_sha256": _sha(parent), "not_after": int(not_after),
                      "channel": channel}, sort_keys=True, separators=(",", ":")).encode()
    return [*blocks, {"block_b64": base64.urlsafe_b64encode(raw).decode(), "sig_hex": holder.sign(raw).hex()}]


def _check_blocks(slip: Slip, root_raw: bytes, blocks: list[dict], *, channel: str, now: int) -> str:
    if not slip.holder_pub_hex:
        return "slip_not_narrowable" if blocks else "ok"
    if not blocks:
        return "slip_needs_holder_block"
    holder = Ed25519PublicKey.from_public_bytes(bytes.fromhex(slip.holder_pub_hex))
    parent, limit = root_raw, slip.expires_at
    for block in blocks:
        try:
            raw = base64.urlsafe_b64decode(block["block_b64"])
            holder.verify(bytes.fromhex(block["sig_hex"]), raw)
            b = json.loads(raw)
        except (InvalidSignature, ValueError, KeyError, TypeError):
            return "slip_block_signature_invalid"
        if b.get("v") != BLOCK_VERSION or b.get("parent_sha256") != _sha(parent):
            return "slip_block_out_of_order"
        if int(b["not_after"]) > limit:
            return "slip_block_widens"
        if b.get("channel") != channel:
            return "slip_channel_mismatch"
        parent, limit = raw, int(b["not_after"])
    if limit - now > MAX_NARROWED_SECONDS:
        return "slip_block_too_long"
    return "ok" if now <= limit else "slip_expired"


def check_slip(signed: SignedSlip, trusted: list[PublicKeys], *, idempotency_key: str, dispute_id: str,
               invoice_id: str, amount_cents: int, now: int | None = None, blocks: list[dict] | None = None,
               channel: str = "api") -> tuple[bool, str]:
    """What the bank does before paying. (ok, reason)."""
    try:
        raw = base64.urlsafe_b64decode(signed.slip_b64)
        slip = Slip.parse(raw)
    except (ValueError, TypeError, KeyError):
        return False, "slip_unreadable"
    if not any(verify_both(keys, raw, signed.sig_hex, signed.pq_sig_hex) for keys in trusted):
        return False, "slip_signature_invalid"
    if (slip.idempotency_key, slip.dispute_id, slip.invoice_id, slip.amount_cents) != (
            idempotency_key, dispute_id, invoice_id, amount_cents):
        return False, "slip_does_not_match_request"
    now = int(time.time()) if now is None else now
    if not slip.issued_at - 300 <= now <= slip.expires_at:
        return False, "slip_expired"
    why = _check_blocks(slip, raw, list(blocks or []), channel=channel, now=now)
    return why == "ok", why
