"""Two signatures on everything that must stay trustworthy for years (idea 33).

Every audit entry and every permission slip is signed twice: with Ed25519 (today's standard) and with ML-DSA-65
(NIST FIPS 204, August 2024, expected to hold up even against a large quantum computer). A check passes only if
both signatures are valid, so a break in either algorithm alone is not enough to forge a record.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric import mldsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey


def _seed(name: str) -> bytes:
    raw = os.environ.get(name, "")
    try:
        seed = bytes.fromhex(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be 64 hex characters") from exc
    if len(seed) != 32:
        raise RuntimeError(f"{name} must decode to exactly 32 bytes")
    return seed


@dataclass(frozen=True)
class PublicKeys:
    ed25519_hex: str
    mldsa_hex: str

    def encode(self) -> str:
        return f"ed25519={self.ed25519_hex};mldsa65={self.mldsa_hex}"

    @classmethod
    def decode(cls, text: str) -> PublicKeys:
        parts = dict(p.split("=", 1) for p in text.split(";") if "=" in p)
        if "ed25519" not in parts or "mldsa65" not in parts:
            raise ValueError("v6 checks need both public keys: 'ed25519=<hex>;mldsa65=<hex>'")
        return cls(parts["ed25519"], parts["mldsa65"])


class HybridSigner:
    def __init__(self, ed25519_seed: bytes, mldsa_seed: bytes):
        self._ed = Ed25519PrivateKey.from_private_bytes(ed25519_seed)
        self._pq = mldsa.MLDSA65PrivateKey.from_seed_bytes(mldsa_seed)

    @classmethod
    def from_env(cls, ed_var: str, pq_var: str) -> HybridSigner:
        return cls(_seed(ed_var), _seed(pq_var))

    def public_keys(self) -> PublicKeys:
        return PublicKeys(self._ed.public_key().public_bytes_raw().hex(),
                          self._pq.public_key().public_bytes_raw().hex())

    def sign(self, message: bytes) -> tuple[str, str]:
        return self._ed.sign(message).hex(), self._pq.sign(message).hex()


def verify_both(keys: PublicKeys, message: bytes, ed_sig_hex: str, pq_sig_hex: str) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(keys.ed25519_hex)).verify(bytes.fromhex(ed_sig_hex), message)
        mldsa.MLDSA65PublicKey.from_public_bytes(bytes.fromhex(keys.mldsa_hex)).verify(bytes.fromhex(pq_sig_hex), message)
    except (InvalidSignature, ValueError, TypeError):
        return False
    return True
