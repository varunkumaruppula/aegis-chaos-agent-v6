"""Per-dispute audit streams: hash-linked, signed twice, add-only for the app, and witnessed from outside.

What this does and does not protect against:
- A changed or forged entry is caught by anyone holding the PUBLIC keys. Each entry carries two signatures,
  Ed25519 and ML-DSA-65 (idea 33); a check needs both, so breaking one algorithm is not enough to forge.
- The database owner can switch the triggers off and delete or rewrite entries. Two things reveal that:
  a receipt of each stream's newest entry kept elsewhere (v5), and, new in v6 (idea 6), checkpoints of the
  whole log that an outside witness co-signs only when the log grew by appending. Once a checkpoint is
  witnessed, removing or rewriting any entry inside it is caught by comparing with the witness's own record.
- Entries are written one at a time across the whole log (one lock), so the log's order is the commit order
  and a checkpoint always covers a prefix of it. The price: refunds commit one after another, a few
  milliseconds each.
"""
from __future__ import annotations

import base64
import hashlib
import json
import struct
from collections import defaultdict
from typing import Any

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from psycopg_pool import AsyncConnectionPool

from trust import merkle
from trust.pq import HybridSigner, PublicKeys, verify_both

GENESIS_HASH = "0" * 64
LOG_ORIGIN = "aegis-audit-log"


def _lock_int64(name: str) -> int:
    return struct.unpack(">q", hashlib.sha256(name.encode("utf-8")).digest()[:8])[0]


_GLOBAL_LOCK = _lock_int64("audit:global")


def _signer() -> HybridSigner:
    return HybridSigner.from_env("AEGIS_ED25519_SEED_HEX", "AEGIS_MLDSA_SEED_HEX")


def audit_public_key_hex() -> str:
    """Both public keys, for anyone who checks the log. Checking never needs the seeds."""
    return _signer().public_keys().encode()


def _compute_entry_hash(stream_id: str, stream_seq: int, prev_hash: str, event_type: str, payload_json: str) -> str:
    raw = f"{stream_id}|{stream_seq}|{prev_hash}|{event_type}|{payload_json}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


async def append_audit_in_tx(conn, stream_id: str, event_type: str, payload: dict[str, Any]) -> str:
    """Appends a signed entry inside the caller's transaction. Call it last in a transaction: after it, the
    transaction holds the log's lock until it commits and must not wait for any other lock."""
    signer = _signer()
    payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_GLOBAL_LOCK,))
    cur = await conn.execute(
        "SELECT stream_seq, entry_hash FROM agent.audit_ledger WHERE stream_id = %s ORDER BY stream_seq DESC LIMIT 1",
        (stream_id,))
    row = await cur.fetchone()
    next_seq = (int(row[0]) + 1) if row else 1
    prev_hash = row[1] if row else GENESIS_HASH
    entry_hash = _compute_entry_hash(stream_id, next_seq, prev_hash, event_type, payload_json)
    sig_hex, pq_sig_hex = signer.sign(entry_hash.encode("utf-8"))
    await conn.execute(
        "INSERT INTO agent.audit_ledger (stream_id, stream_seq, event_type, payload_json, prev_hash, entry_hash, "
        "signature_hex, pq_signature_hex) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (stream_id, next_seq, event_type, payload_json, prev_hash, entry_hash, sig_hex, pq_sig_hex))
    return entry_hash


async def append_audit_standalone(pool: AsyncConnectionPool, stream_id: str, event_type: str,
                                  payload: dict[str, Any]) -> str:
    async with pool.connection() as conn:
        async with conn.transaction():
            return await append_audit_in_tx(conn, stream_id, event_type, payload)


async def audit_receipt(pool: AsyncConnectionPool) -> dict[str, list]:
    """The newest entry of every stream: {stream_id: [stream_seq, entry_hash]}. Keep it outside the database."""
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT DISTINCT ON (stream_id) stream_id, stream_seq, entry_hash "
                                 "FROM agent.audit_ledger ORDER BY stream_id, stream_seq DESC")
        return {row[0]: [int(row[1]), row[2]] for row in await cur.fetchall()}


async def _leaves(pool: AsyncConnectionPool) -> list[bytes]:
    """One leaf per entry, in log order, recomputed from the entry's content (not its stored hash), so changing
    any word of any witnessed entry changes the tree's root."""
    async with pool.connection() as conn:
        rows = await (await conn.execute("SELECT stream_id, stream_seq, prev_hash, event_type, payload_json "
                                         "FROM agent.audit_ledger ORDER BY seq_id")).fetchall()
    return [bytes.fromhex(_compute_entry_hash(r[0], int(r[1]), r[2], r[3], r[4])) for r in rows]


def checkpoint_text(size: int, root: bytes) -> str:
    return f"{LOG_ORIGIN}\n{size}\n{base64.b64encode(root).decode()}\n"


async def publish_checkpoint(pool: AsyncConnectionPool, witness_url: str) -> dict[str, Any]:
    """Signs a checkpoint of the whole log and has the outside witness co-sign it (idea 6)."""
    leaves = await _leaves(pool)
    size, root = len(leaves), merkle.root(leaves)
    text = checkpoint_text(size, root)
    sig, pq_sig = _signer().sign(text.encode())
    async with httpx.AsyncClient(base_url=witness_url, timeout=10.0) as client:
        old = (await client.get(f"/state/{LOG_ORIGIN}")).json()["size"]
        proof = merkle.consistency_proof(old, leaves) if 0 < old <= size else []
        resp = await client.post("/add-checkpoint", json={
            "origin": LOG_ORIGIN, "old_size": old, "checkpoint_text": text, "log_sig_hex": sig,
            "log_pq_sig_hex": pq_sig, "proof_hex": [p.hex() for p in proof]})
    if resp.status_code != 200:
        raise AssertionError(f"The witness refused the checkpoint: {resp.status_code} {resp.text}")
    cosig = resp.json()["cosignature_hex"]
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO agent.audit_checkpoints (tree_size, root_hash_hex, checkpoint_text, witness_cosig) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT (tree_size) DO NOTHING", (size, root.hex(), text, cosig))
        await conn.commit()
    return {"size": size, "root_hex": root.hex(), "text": text, "cosignature_hex": cosig}


async def verify_against_witness(pool: AsyncConnectionPool, witness_url: str, witness_key_hex: str) -> int:
    """Checks the log against the witness's own record. Returns the witnessed size."""
    async with httpx.AsyncClient(base_url=witness_url, timeout=10.0) as client:
        state = (await client.get(f"/state/{LOG_ORIGIN}")).json()
    size = int(state["size"])
    if size == 0:
        return 0
    leaves = await _leaves(pool)
    if len(leaves) < size:
        raise AssertionError(f"Entries removed since the witnessed checkpoint: the witness saw {size}, "
                             f"the log has {len(leaves)}")
    if merkle.root(leaves[:size]).hex() != state["root_hex"]:
        raise AssertionError("Entries rewritten or removed inside the witnessed checkpoint")
    async with pool.connection() as conn:
        row = await (await conn.execute("SELECT checkpoint_text, witness_cosig FROM agent.audit_checkpoints "
                                        "WHERE tree_size = %s", (size,))).fetchone()
    if row is not None:
        try:
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(witness_key_hex)).verify(
                bytes.fromhex(row[1]), row[0].encode())
        except (InvalidSignature, ValueError) as exc:
            raise AssertionError("The stored co-signature is not the witness's") from exc
    return size


async def verify_all_audit_streams(pool: AsyncConnectionPool, public_keys: str,
                                   receipt: dict[str, list] | None = None) -> tuple[int, int]:
    """Verifies contiguous stream_seq, SHA-256 hash links and both signatures across every stream, and, given
    a receipt kept outside the database, that no stream lost or rewrote entries the receipt saw."""
    keys = PublicKeys.decode(public_keys)
    async with pool.connection() as conn:
        rows = await (await conn.execute(
            "SELECT stream_id, stream_seq, event_type, payload_json, prev_hash, entry_hash, signature_hex, "
            "pq_signature_hex FROM agent.audit_ledger ORDER BY stream_id ASC, stream_seq ASC")).fetchall()

    by_stream: dict[str, list[tuple]] = defaultdict(list)
    for row in rows:
        by_stream[row[0]].append(row)

    for stream_id, entries in by_stream.items():
        expected_seq, expected_prev = 1, GENESIS_HASH
        for _, stream_seq, event_type, payload_json, prev_hash, entry_hash, sig_hex, pq_sig_hex in entries:
            if int(stream_seq) != expected_seq:
                raise AssertionError(f"Sequence gap on {stream_id}: got {stream_seq}, expected {expected_seq}")
            if prev_hash != expected_prev:
                raise AssertionError(f"Hash chain break on {stream_id}#{stream_seq}")
            if _compute_entry_hash(stream_id, int(stream_seq), prev_hash, event_type, payload_json) != entry_hash:
                raise AssertionError(f"Payload tamper detected on {stream_id}#{stream_seq}")
            if not verify_both(keys, entry_hash.encode("utf-8"), sig_hex, pq_sig_hex):
                raise AssertionError(f"Invalid signature on {stream_id}#{stream_seq}")
            expected_seq += 1
            expected_prev = entry_hash

    for stream_id, (seq, entry_hash) in (receipt or {}).items():
        kept = by_stream.get(stream_id, [])
        if len(kept) < seq or kept[seq - 1][5] != entry_hash:
            raise AssertionError(f"Entries removed or rewritten on {stream_id} since the receipt (#{seq})")

    return len(by_stream), len(rows)
