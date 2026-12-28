"""The vault (ideas 12 and 13): the only place that can sign a permission slip the bank will accept.

It runs apart from the agent's app, with its own database role, and checks everything again on its own:
- A refund no person approved: at most $500 each, and at most $1,500 in any hour and $6,000 in any day in
  total. These limits hold even if the agent's app, its AI and its database rights are all in an attacker's
  hands: that is the worst-case number (idea 13), proven for this logic in proof/vault_limits.dfy.
- A refund a person approved: every approval's signature is checked against the manager's registered key
  (device key or passkey), the approval must be for exactly this refund, signed by someone other than the
  person who started it, within the manager's own limit, used only once, and above $1,500 signed by two
  different managers.
- A refund from a bulk mandate (idea 28): the mandate's signature, the invoice on its list, once per invoice,
  and a total within the signer's limit.

The signing key comes from the key service only if this code is unchanged (trust/attest.py).
"""
from __future__ import annotations

import hashlib
import json
import os
import struct
import time
import uuid
from contextlib import asynccontextmanager
from typing import NoReturn

import urllib.error
import urllib.request
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from psycopg_pool import ConnectionPool
from pydantic import BaseModel

from money.slips import SignedSlip, new_slip, sign_slip
from people.approval_core import (AUTO_APPROVE_CAP_CENTS, Approval, ApproverKey, people_check, signature_ok)
from trust.attest import open_sealed
from trust.pq import HybridSigner

HOUR_LIMIT_CENTS = 150_000
DAY_LIMIT_CENTS = 600_000
APPROVAL_GRACE_SECONDS = 24 * 3600

DSN = os.environ["DATABASE_URL"]
KMS_URL = os.environ.get("KMS_URL", "http://kms:9200")
if not KMS_URL.startswith(("http://", "https://")):
    raise RuntimeError("KMS_URL must be an http(s) address")
pool = ConnectionPool(conninfo=DSN, min_size=1, max_size=8, open=False)
STATE: dict[str, object] = {"signer": None, "why_no_key": "not asked yet"}


def _get_key() -> None:
    """Asks the key service for the signing seeds, sealed to a key made for this one request."""
    own = X25519PrivateKey.generate()
    body = json.dumps({"recipient_pub_hex": own.public_key().public_bytes_raw().hex()}).encode()
    for _ in range(40):
        req = urllib.request.Request(f"{KMS_URL}/release", data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=3.0) as resp:  # noqa: S310  # nosec B310 (an http(s) address, checked at start)
                answer = json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            STATE["why_no_key"] = json.loads(exc.read() or b"{}").get("detail", str(exc))
            return
        except OSError as exc:
            STATE["why_no_key"] = f"key service unreachable: {exc!r}"
            time.sleep(0.5)
            continue
        seeds = open_sealed(own, answer["sealed"])
        STATE["signer"] = HybridSigner(seeds[:32], seeds[32:64])
        STATE["why_no_key"] = None
        return


@asynccontextmanager
async def lifespan(_: FastAPI):
    pool.open(wait=True)
    _get_key()
    try:
        yield
    finally:
        pool.close()


app = FastAPI(lifespan=lifespan)


class SlipRequest(BaseModel):
    idempotency_key: str
    dispute_id: str
    invoice_id: str
    request_id: str
    initiator_id: str
    amount_cents: int
    approval_ids: list[str] = []
    bulk_mandate_id: str | None = None
    holder_pub_hex: str = ""  # the relay's public key: the slip is then valid only with its narrowing block


def _refuse(code: str, status: int = 403) -> NoReturn:
    raise HTTPException(status_code=status, detail=code)


def _lock(conn, name: str) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(%s)",
                 (struct.unpack(">q", hashlib.sha256(name.encode()).digest()[:8])[0],))


def _keys(conn, approver_ids: list[str]) -> dict[str, ApproverKey]:
    rows = conn.execute(
        "SELECT approver_id, key_type, public_key_hex, rp_id, limit_cents FROM agent.approver_keys "
        "WHERE approver_id = ANY(%s) AND revoked_at IS NULL", (approver_ids,)).fetchall()
    return {r[0]: ApproverKey(r[0], r[1], r[2], r[3], int(r[4])) for r in rows}


def _check_approvals(conn, req: SlipRequest, now: int) -> None:
    rows = conn.execute(
        "SELECT approval_id, dispute_id, invoice_id, request_id, amount_cents, approver_id, expires_epoch, "
        "initiator_id, signature_hex, webauthn_json, sign_count FROM agent.approvals WHERE approval_id = ANY(%s)",
        (req.approval_ids,)).fetchall()
    if len(rows) != len(set(req.approval_ids)):
        _refuse("approval_not_found")
    keys = _keys(conn, [r[5] for r in rows])
    approvals = []
    for r in rows:
        a = Approval(r[0], r[1], r[2], r[3], int(r[4]), r[5], int(r[6]), r[7])
        if (a.dispute_id, a.invoice_id, a.request_id, a.amount_cents) != (
                req.dispute_id, req.invoice_id, req.request_id, req.amount_cents):
            _refuse("approval_for_another_refund")
        if now > a.expires_epoch + APPROVAL_GRACE_SECONDS:
            _refuse("approval_too_old")
        key = keys.get(a.approver_id)
        # The passkey counter was checked when the approval was recorded; here only the signature is re-checked.
        if key is None or not signature_ok(key, a, r[8], r[9], previous_sign_count=max(0, int(r[10] or 0) - 1))[0]:
            _refuse("approval_signature_invalid")
        approvals.append(a)
    ok, why = people_check(approvals, initiator_id=req.initiator_id, amount_cents=req.amount_cents,
                           limits={k: v.limit_cents for k, v in keys.items()})
    if not ok:
        _refuse(why)
    used = conn.execute("SELECT approval_id FROM vault.used_approvals WHERE approval_id = ANY(%s)",
                        (req.approval_ids,)).fetchall()
    if used:
        _refuse("approval_already_used")


def _bulk_message(m: tuple) -> bytes:
    mandate_id, incident_id, invoice_ids, amount, approver_id, expires = m
    return json.dumps(["aegis-bulk-v1", mandate_id, incident_id, sorted(invoice_ids), int(amount), approver_id,
                       int(expires)], separators=(",", ":")).encode()


def _check_bulk(conn, req: SlipRequest, now: int) -> None:
    row = conn.execute("SELECT mandate_id, incident_id, invoice_ids, amount_cents, approver_id, expires_epoch, "
                       "signature_hex FROM agent.bulk_mandates WHERE mandate_id = %s", (req.bulk_mandate_id,)).fetchone()
    if row is None:
        _refuse("bulk_mandate_not_found")
    key = _keys(conn, [row[4]]).get(row[4])
    if key is None or key.key_type != "ed25519":
        _refuse("bulk_mandate_signer_unknown")
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(key.public_key_hex)).verify(
            bytes.fromhex(row[6]), _bulk_message(row[:6]))
    except (InvalidSignature, ValueError):
        _refuse("bulk_mandate_signature_invalid")
    if req.invoice_id not in row[2] or req.amount_cents != int(row[3]):
        _refuse("bulk_mandate_does_not_cover_this_refund")
    if now > int(row[5]):
        _refuse("bulk_mandate_expired")
    if int(row[3]) * len(row[2]) > key.limit_cents:
        _refuse("bulk_mandate_over_signer_limit")
    if conn.execute("SELECT 1 FROM vault.used_bulk WHERE mandate_id = %s AND invoice_id = %s",
                    (req.bulk_mandate_id, req.invoice_id)).fetchone():
        _refuse("bulk_mandate_already_used_for_invoice")


def _vault_now(conn):
    """The vault's clock never goes backwards (the proof in proof/vault_limits.dfy needs that): if the database
    clock was set back, the time of the last slip is used instead."""
    return conn.execute("SELECT GREATEST(clock_timestamp(), COALESCE(MAX(issued_at), '-infinity')) "
                        "FROM vault.issued_slips").fetchone()[0]


def _check_autonomous(conn, req: SlipRequest, now_ts) -> None:
    if req.amount_cents > AUTO_APPROVE_CAP_CENTS:
        _refuse("needs_a_person")
    hour, day = conn.execute(
        "SELECT COALESCE(SUM(amount_cents) FILTER (WHERE issued_at > %s - interval '1 hour'), 0), "
        "COALESCE(SUM(amount_cents), 0) FROM vault.issued_slips "
        "WHERE autonomous AND issued_at > %s - interval '24 hours' AND issued_at <= %s",
        (now_ts, now_ts, now_ts)).fetchone()
    if int(hour) + req.amount_cents > HOUR_LIMIT_CENTS:
        _refuse("vault_hour_limit")
    if int(day) + req.amount_cents > DAY_LIMIT_CENTS:
        _refuse("vault_day_limit")


def _holder(pub_hex: str) -> str:
    if pub_hex and (len(pub_hex) != 64 or any(c not in "0123456789abcdef" for c in pub_hex)):
        _refuse("holder_key_unreadable", 422)
    return pub_hex


@app.post("/slips")
def issue_slip(req: SlipRequest):
    signer = STATE["signer"]
    if not isinstance(signer, HybridSigner):
        return JSONResponse(status_code=503, content={"detail": "vault_has_no_key", "why": STATE["why_no_key"]})
    if req.amount_cents <= 0:
        _refuse("non_positive_amount", 422)
    now = int(time.time())
    with pool.connection() as conn:
        with conn.transaction():
            _lock(conn, "vault:slips")  # one slip at a time, so the limits below cannot be raced
            old = conn.execute("SELECT dispute_id, invoice_id, amount_cents, slip_b64, sig_hex, pq_sig_hex "
                               "FROM vault.issued_slips WHERE idempotency_key = %s", (req.idempotency_key,)).fetchone()
            if old:
                if (old[0], old[1], int(old[2])) != (req.dispute_id, req.invoice_id, req.amount_cents):
                    _refuse("slip_conflict", 409)
                if SignedSlip(old[3], old[4], old[5]).slip.holder_pub_hex != req.holder_pub_hex:
                    _refuse("slip_conflict", 409)  # the same refund, but for a different holder
                return {"slip_b64": old[3], "sig_hex": old[4], "pq_sig_hex": old[5], "replayed": True}
            autonomous = not req.approval_ids and req.bulk_mandate_id is None
            now_ts = _vault_now(conn)
            if req.bulk_mandate_id is not None:
                _check_bulk(conn, req, now)
            elif req.approval_ids:
                _check_approvals(conn, req, now)
            else:
                _check_autonomous(conn, req, now_ts)
            slip = new_slip(slip_id=f"slip_{uuid.uuid4().hex[:16]}", idempotency_key=req.idempotency_key,
                            dispute_id=req.dispute_id, invoice_id=req.invoice_id, amount_cents=req.amount_cents,
                            autonomous=autonomous, approval_ids=sorted(req.approval_ids), now=now,
                            holder_pub_hex=_holder(req.holder_pub_hex))
            signed: SignedSlip = sign_slip(signer, slip)
            conn.execute(
                "INSERT INTO vault.issued_slips (slip_id, idempotency_key, dispute_id, invoice_id, amount_cents, "
                "autonomous, approval_ids, bulk_mandate_id, slip_b64, sig_hex, pq_sig_hex, issued_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (slip.slip_id, req.idempotency_key, req.dispute_id, req.invoice_id, req.amount_cents, autonomous,
                 sorted(req.approval_ids), req.bulk_mandate_id, signed.slip_b64, signed.sig_hex, signed.pq_sig_hex,
                 now_ts))
            for approval_id in req.approval_ids:
                conn.execute("INSERT INTO vault.used_approvals (approval_id, slip_id) VALUES (%s, %s)",
                             (approval_id, slip.slip_id))
            if req.bulk_mandate_id is not None:
                conn.execute("INSERT INTO vault.used_bulk (mandate_id, invoice_id, slip_id) VALUES (%s, %s, %s)",
                             (req.bulk_mandate_id, req.invoice_id, slip.slip_id))
    return {"slip_b64": signed.slip_b64, "sig_hex": signed.sig_hex, "pq_sig_hex": signed.pq_sig_hex, "replayed": False}


@app.get("/public-keys")
def public_keys():
    signer = STATE["signer"]
    if not isinstance(signer, HybridSigner):
        raise HTTPException(status_code=503, detail="vault_has_no_key")
    keys = signer.public_keys()
    return {"ed25519_hex": keys.ed25519_hex, "mldsa_hex": keys.mldsa_hex}


@app.get("/health")
def health():
    with pool.connection() as conn:
        conn.execute("SELECT 1")
    return {"ok": True, "has_key": isinstance(STATE["signer"], HybridSigner), "why_no_key": STATE["why_no_key"]}


@app.get("/limits")
def limits():
    """What the control room shows: autonomous money out in the last hour and day, against the vault's limits."""
    with pool.connection() as conn:
        hour, day = conn.execute(
            "SELECT COALESCE(SUM(amount_cents) FILTER (WHERE issued_at > clock_timestamp() - interval '1 hour'), 0), "
            "COALESCE(SUM(amount_cents), 0) FROM vault.issued_slips "
            "WHERE autonomous AND issued_at > clock_timestamp() - interval '24 hours'").fetchone()
    return {"hour_cents": int(hour), "hour_limit_cents": HOUR_LIMIT_CENTS, "day_cents": int(day),
            "day_limit_cents": DAY_LIMIT_CENTS, "per_refund_cents": AUTO_APPROVE_CAP_CENTS}
