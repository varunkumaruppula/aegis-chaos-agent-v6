"""Passkey approvals (idea 4): checking a WebAuthn assertion, as a bank's server would.

A manager approves on their phone with a passkey. The phone signs two things together: authenticatorData (which
site, whether the person was present and verified, a counter) and a hash of clientDataJSON (which carries the
challenge, here the hash of the exact approval). This file checks what the W3C WebAuthn spec's section on
verifying an authentication assertion asks for: type, challenge, origin, the site's hash, the user-present and
user-verified flags, the counter, and the ES256 signature.

The verifier is real. The phone is not: SoftwarePasskey below stands in for one in the tests. A real phone keeps
the key in its secure hardware, and a browser builds clientDataJSON; nothing else changes on the server side.
"""
from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

ALLOWED_ORIGINS = frozenset({"https://approvals.aegis.example"})
FLAG_USER_PRESENT = 0x01
FLAG_USER_VERIFIED = 0x04


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass(frozen=True)
class Assertion:
    authenticator_data: bytes
    client_data_json: bytes
    signature: bytes

    def to_json(self) -> str:
        return json.dumps({"authenticatorData": b64url(self.authenticator_data),
                           "clientDataJSON": b64url(self.client_data_json),
                           "signature": b64url(self.signature)}, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> Assertion:
        d = json.loads(text)
        return cls(b64url_decode(d["authenticatorData"]), b64url_decode(d["clientDataJSON"]), b64url_decode(d["signature"]))


def sign_count_of(assertion: Assertion) -> int:
    return int.from_bytes(assertion.authenticator_data[33:37], "big")


def verify_assertion(public_key_hex: str, rp_id: str, challenge: bytes, assertion: Assertion,
                     *, previous_sign_count: int) -> tuple[bool, str]:
    """(ok, reason). public_key_hex is the uncompressed P-256 point (04 || X || Y) registered for the passkey."""
    try:
        client = json.loads(assertion.client_data_json)
    except ValueError:
        return False, "client_data_not_json"
    if client.get("type") != "webauthn.get":
        return False, "wrong_type"
    if client.get("challenge") != b64url(challenge):
        return False, "wrong_challenge"
    if client.get("origin") not in ALLOWED_ORIGINS:
        return False, "wrong_origin"
    auth = assertion.authenticator_data
    if len(auth) < 37 or auth[:32] != hashlib.sha256(rp_id.encode()).digest():
        return False, "wrong_site"
    if not auth[32] & FLAG_USER_PRESENT:
        return False, "user_not_present"
    if not auth[32] & FLAG_USER_VERIFIED:
        return False, "user_not_verified"
    count = sign_count_of(assertion)
    if (count or previous_sign_count) and count <= previous_sign_count:
        return False, "counter_went_back"  # the spec's sign that the passkey may have been copied
    try:
        key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), bytes.fromhex(public_key_hex))
        key.verify(assertion.signature, auth + hashlib.sha256(assertion.client_data_json).digest(),
                   ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ValueError):
        return False, "bad_signature"
    return True, "ok"


class SoftwarePasskey:
    """A stand-in for a phone's passkey, for the tests only."""

    def __init__(self, rp_id: str = "approvals.aegis.example", origin: str = "https://approvals.aegis.example"):
        self._key = ec.generate_private_key(ec.SECP256R1())
        self.rp_id, self.origin, self.counter = rp_id, origin, 0

    def public_key_hex(self) -> str:
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        return self._key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint).hex()

    def sign(self, challenge: bytes, *, verified: bool = True, origin: str | None = None,
             counter: int | None = None) -> Assertion:
        self.counter = self.counter + 1 if counter is None else counter
        flags = FLAG_USER_PRESENT | (FLAG_USER_VERIFIED if verified else 0)
        auth = hashlib.sha256(self.rp_id.encode()).digest() + bytes([flags]) + self.counter.to_bytes(4, "big")
        client = json.dumps({"type": "webauthn.get", "challenge": b64url(challenge),
                             "origin": origin or self.origin, "crossOrigin": False}, separators=(",", ":")).encode()
        sig = self._key.sign(auth + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return Assertion(auth, client, sig)
