"""A stand-in for AWS Nitro Enclaves attestation with AWS KMS (idea 12).

The real thing: the enclave's hardware measures the enclave image (PCR0, a SHA-384 hash) and signs that
measurement; AWS KMS releases a key only when the signed measurement matches the key policy. So a changed vault
cannot obtain the signing key, even when its owner runs it.

The stand-in: a separate key service (kms_service) reads the vault's code files itself, read-only, hashes them
with SHA-384 and releases the vault's signing seeds only when the hash matches its policy. The seeds travel
encrypted to a one-time X25519 key that the vault made for this request. The weak spot compared with Nitro:
here nothing proves that the files the key service reads are the code that is running. In this project the
vault runs exactly those mounted files, by how docker-compose.yml is written.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

# The vault's code: everything it imports from this project. Change one byte and the measurement changes.
VAULT_FILES = (
    "vault_service/app.py",
    "trust/pq.py",
    "trust/attest.py",
    "money/slips.py",
    "people/approval_core.py",
    "people/webauthn.py",
)


def measure(root: Path, files: tuple[str, ...] = VAULT_FILES) -> str:
    h = hashlib.sha384()
    for rel in sorted(files):
        h.update(rel.encode() + b"\x00")
        h.update((root / rel).read_bytes())
        h.update(b"\x00")
    return h.hexdigest()


def _key(shared: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(shared)


def seal(recipient_pub_hex: str, plaintext: bytes) -> dict[str, str]:
    """The key service encrypts the seeds to the vault's one-time public key."""
    eph = X25519PrivateKey.generate()
    shared = eph.exchange(X25519PublicKey.from_public_bytes(bytes.fromhex(recipient_pub_hex)))
    nonce = os.urandom(12)
    ct = AESGCM(_key(shared, b"aegis-kms-release-v1")).encrypt(nonce, plaintext, None)
    return {"sender_pub_hex": eph.public_key().public_bytes_raw().hex(), "nonce_hex": nonce.hex(),
            "ciphertext_hex": ct.hex()}


def open_sealed(own_key: X25519PrivateKey, sealed: dict[str, str]) -> bytes:
    shared = own_key.exchange(X25519PublicKey.from_public_bytes(bytes.fromhex(sealed["sender_pub_hex"])))
    return AESGCM(_key(shared, b"aegis-kms-release-v1")).decrypt(
        bytes.fromhex(sealed["nonce_hex"]), bytes.fromhex(sealed["ciphertext_hex"]), None)


if __name__ == "__main__":  # python -m trust.attest  -> prints the measurement for the key service's policy
    print(measure(Path(__file__).resolve().parents[1]))
