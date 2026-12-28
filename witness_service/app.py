"""The outside witness (idea 6), in the spirit of the C2SP tlog-witness protocol.

It keeps, for each log it watches, the size and root hash of the last checkpoint it co-signed. It co-signs a
new checkpoint only if (1) the log's own keys signed it and (2) a Merkle consistency proof shows the new tree is
the old tree with entries added at the end. So once a checkpoint is witnessed, no one, the log's owner included,
can later delete or rewrite an entry inside it without the witness refusing and the stored co-signature
exposing it. The witness keeps its state in its own storage, which the log's owner cannot reach.
"""
from __future__ import annotations

import base64
import os
import sqlite3
import threading
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from trust.merkle import verify_consistency
from trust.pq import PublicKeys, verify_both

DB_PATH = Path(os.environ.get("WITNESS_DB", "/data/witness.db"))
KEY = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(os.environ["WITNESS_SEED_HEX"]))
LOG_KEYS = {}
for line in Path(os.environ.get("WITNESS_LOG_KEYS_FILE", "/keys/log_pubkeys.txt")).read_text().splitlines():
    if line.strip() and not line.startswith("#"):
        origin, encoded = line.split(" ", 1)
        LOG_KEYS[origin] = PublicKeys.decode(encoded.strip())
_LOCK = threading.Lock()
app = FastAPI()


def _db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("CREATE TABLE IF NOT EXISTS state (origin TEXT PRIMARY KEY, size INTEGER, root_hex TEXT)")
    return conn


class AddCheckpoint(BaseModel):
    origin: str
    old_size: int
    checkpoint_text: str
    log_sig_hex: str
    log_pq_sig_hex: str
    proof_hex: list[str]


def parse_checkpoint(text: str) -> tuple[str, int, bytes]:
    lines = text.split("\n")
    if len(lines) < 4 or lines[-1] != "":
        raise ValueError("a checkpoint is three lines, each ending in a newline")
    return lines[0], int(lines[1]), base64.b64decode(lines[2], validate=True)


@app.post("/add-checkpoint")
def add_checkpoint(req: AddCheckpoint):
    keys = LOG_KEYS.get(req.origin)
    if keys is None:
        raise HTTPException(status_code=404, detail="unknown_log")
    if not verify_both(keys, req.checkpoint_text.encode(), req.log_sig_hex, req.log_pq_sig_hex):
        raise HTTPException(status_code=403, detail="log_signature_invalid")
    try:
        origin, size, root = parse_checkpoint(req.checkpoint_text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if origin != req.origin:
        raise HTTPException(status_code=400, detail="origin_mismatch")
    with _LOCK, _db() as conn:
        row = conn.execute("SELECT size, root_hex FROM state WHERE origin = ?", (origin,)).fetchone()
        stored_size, stored_root = (row[0], bytes.fromhex(row[1])) if row else (0, b"")
        if req.old_size != stored_size:
            return JSONResponse(status_code=409, content={"detail": "old_size_mismatch", "stored_size": stored_size})
        proof = [bytes.fromhex(p) for p in req.proof_hex]
        if size < stored_size or (stored_size and not verify_consistency(stored_size, size, stored_root, root, proof)):
            raise HTTPException(status_code=422, detail="not_an_extension_of_the_last_checkpoint")
        conn.execute("INSERT INTO state (origin, size, root_hex) VALUES (?, ?, ?) ON CONFLICT(origin) DO UPDATE "
                     "SET size = excluded.size, root_hex = excluded.root_hex", (origin, size, root.hex()))
    return {"cosignature_hex": KEY.sign(req.checkpoint_text.encode()).hex(),
            "witness_key_hex": KEY.public_key().public_bytes_raw().hex()}


@app.get("/state/{origin}")
def state(origin: str):
    with _db() as conn:
        row = conn.execute("SELECT size, root_hex FROM state WHERE origin = ?", (origin,)).fetchone()
    return {"size": row[0] if row else 0, "root_hex": row[1] if row else ""}


@app.get("/public-key")
def public_key():
    return {"witness_key_hex": KEY.public_key().public_bytes_raw().hex()}


@app.post("/admin/reset")
def reset():
    """Test-only: the test suite empties the log before each test, so the witness must forget it too."""
    if os.environ.get("WITNESS_TEST_ENDPOINTS") != "1":
        raise HTTPException(status_code=404, detail="not_found")
    with _LOCK, _db() as conn:
        conn.execute("DELETE FROM state")
    return {"ok": True}


@app.get("/health")
def health():
    return {"ok": True}
