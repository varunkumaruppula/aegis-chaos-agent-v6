"""The key service stand-in (idea 12): gives the vault its signing seeds only if the vault's code is unchanged.

See trust/attest.py for what this imitates (AWS Nitro Enclaves attestation with AWS KMS) and where it falls short.
"""
from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from trust.attest import measure, seal

MEASURED_ROOT = Path(os.environ.get("MEASURED_ROOT", "/measured"))
EXPECTED = os.environ.get("KMS_EXPECTED_MEASUREMENT", "")
app = FastAPI()


class ReleaseReq(BaseModel):
    recipient_pub_hex: str


def _seeds() -> bytes:
    ed, pq = bytes.fromhex(os.environ["VAULT_ED25519_SEED_HEX"]), bytes.fromhex(os.environ["VAULT_MLDSA_SEED_HEX"])
    if len(ed) != 32 or len(pq) != 32:
        raise RuntimeError("vault seeds must be 32 bytes each")
    return ed + pq


@app.post("/release")
def release(req: ReleaseReq):
    got = measure(MEASURED_ROOT)
    if not EXPECTED or got != EXPECTED:
        raise HTTPException(status_code=403, detail=f"measurement_mismatch: vault code measures {got[:16]}..., "
                                                    f"policy allows {EXPECTED[:16] or 'nothing'}...")
    return {"measurement": got, "sealed": seal(req.recipient_pub_hex, _seeds())}


@app.get("/measurement")
def current_measurement():
    got = measure(MEASURED_ROOT)
    return {"measurement": got, "policy": EXPECTED, "match": got == EXPECTED}


@app.get("/health")
def health():
    return {"ok": True}
