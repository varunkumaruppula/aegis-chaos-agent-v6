"""Forget a customer without breaking the history (idea 31): crypto-shredding.

Each customer's ticket text is encrypted with a data key of their own (AES-256-GCM). The data key is stored
wrapped by a master key (a stand-in for a key management service). To forget a customer, the privacy officer
deletes their data key: the encrypted text stays where it is, so nothing in any history has to change, but it
can never be read again.

The catch: any copy that slipped out unencrypted (a log line, an analytics event) survives the shredding.
tests/test_v6_trust.py checks the places this project writes to.
"""
from __future__ import annotations

import os
import secrets

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class CustomerForgotten(LookupError):
    """The customer's key was deleted: their data cannot be read any more."""


def _master() -> AESGCM:
    raw = bytes.fromhex(os.environ.get("AEGIS_MASTER_KEY_HEX", ""))
    if len(raw) != 32:
        raise RuntimeError("AEGIS_MASTER_KEY_HEX must be 64 hex characters (the key service stand-in)")
    return AESGCM(raw)


def _wrap(data_key: bytes, customer_ref: str) -> str:
    nonce = secrets.token_bytes(12)
    return (nonce + _master().encrypt(nonce, data_key, b"subject-key:" + customer_ref.encode())).hex()


def _unwrap(wrapped_hex: str, customer_ref: str) -> bytes:
    raw = bytes.fromhex(wrapped_hex)
    return _master().decrypt(raw[:12], raw[12:], b"subject-key:" + customer_ref.encode())


async def _data_key(conn, customer_ref: str, create: bool) -> bytes:
    row = await (await conn.execute(
        "SELECT wrapped_key_hex FROM agent.subject_keys WHERE customer_ref = %s", (customer_ref,))).fetchone()
    if row:
        return _unwrap(row[0], customer_ref)
    if not create:
        raise CustomerForgotten(customer_ref)
    key = AESGCM.generate_key(bit_length=256)
    cur = await conn.execute(
        "INSERT INTO agent.subject_keys (customer_ref, wrapped_key_hex) VALUES (%s, %s) "
        "ON CONFLICT (customer_ref) DO NOTHING RETURNING customer_ref", (customer_ref, _wrap(key, customer_ref)))
    if await cur.fetchone() is None:  # another request created it first
        return await _data_key(conn, customer_ref, create=False)
    return key


async def encrypt_for(conn, customer_ref: str, plaintext: str, *, context: str) -> tuple[str, str]:
    key = await _data_key(conn, customer_ref, create=True)
    nonce = secrets.token_bytes(12)
    return AESGCM(key).encrypt(nonce, plaintext.encode(), context.encode()).hex(), nonce.hex()


async def decrypt_for(conn, customer_ref: str, enc_hex: str, nonce_hex: str, *, context: str) -> str:
    key = await _data_key(conn, customer_ref, create=False)
    return AESGCM(key).decrypt(bytes.fromhex(nonce_hex), bytes.fromhex(enc_hex), context.encode()).decode()


def forget_customer(privacy_conn, customer_ref: str) -> bool:
    """Runs as privacy_officer (the app's role cannot delete keys). True if there was a key to delete."""
    cur = privacy_conn.execute("DELETE FROM agent.subject_keys WHERE customer_ref = %s", (customer_ref,))
    return cur.rowcount == 1
