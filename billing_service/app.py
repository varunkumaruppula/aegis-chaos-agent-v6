"""The bank stand-in, v6: closer to a real payment processor (ideas 7, 12 and 26).

- Every call needs the merchant's API key, and a refund needs a permission slip signed by the vault, checked
  against keys the bank's administrator pinned (money/slips.py). No slip, no money.
- A refund goes back to the original card charge only (there is no field for anywhere else), and the refunds of
  a charge can never add up to more than the charge.
- Idempotency-Key as in the IETF draft: missing key 400, the same key with a different request 422, a repeat of
  the same request returns the first answer. Errors are RFC 9457 problem+json.
- Refunds to a closed card are accepted as pending and fail later, as with real banks. An event feed reports
  every change; for tests it can deliver events twice and out of order.
- Disputes: a pre-dispute the merchant's rules cover is refunded at once (Rapid Dispute Resolution style); any
  other is a chargeback in progress, and the charge cannot be refunded meanwhile.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel

from money.slips import SignedSlip, check_slip
from trust.pq import PublicKeys

DSN = os.environ["DATABASE_URL"]
API_KEY = os.environ.get("BANK_API_KEY", "")
TEST_ENDPOINTS = os.environ.get("BILLING_TEST_ENDPOINTS") == "1"
pool = ConnectionPool(conninfo=DSN, min_size=2, max_size=16, open=False, kwargs={"row_factory": dict_row})
TRUSTED: list[PublicKeys] = []
FEED_CHAOS = {"duplicates": False, "shuffle": False, "seed": 0}


def _load_trusted() -> None:
    TRUSTED.clear()
    path = Path(os.environ.get("BANK_TRUSTED_SLIP_KEYS_FILE", "/keys/vault_pubkeys.txt"))
    for line in path.read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            TRUSTED.append(PublicKeys.decode(line.split(" ", 1)[1].strip()))


@asynccontextmanager
async def lifespan(_: FastAPI):
    _load_trusted()
    pool.open(wait=True)
    try:
        yield
    finally:
        pool.close()


app = FastAPI(lifespan=lifespan)


def problem(status: int, kind: str, detail: str = "") -> JSONResponse:
    return JSONResponse(status_code=status, media_type="application/problem+json",
                        content={"type": f"https://bank.example/problems/{kind}", "title": kind.replace("_", " "),
                                 "status": status, "detail": detail or kind})


@app.middleware("http")
async def merchant_key(request: Request, call_next):
    if request.url.path != "/health" and request.headers.get("authorization") != f"Bearer {API_KEY}":
        return problem(401, "missing_or_wrong_api_key")
    return await call_next(request)


class RefundReq(BaseModel):
    dispute_id: str
    invoice_id: str
    amount_cents: int
    slip_b64: str = ""
    slip_sig_hex: str = ""
    slip_pq_sig_hex: str = ""
    slip_blocks: list[dict] = []  # narrowing blocks from the slip's holder (money/slips.py)

    def fingerprint(self) -> str:
        """What the IETF draft calls the request fingerprint: the business content, not the slip's transport."""
        return hashlib.sha256(json.dumps([self.dispute_id, self.invoice_id, self.amount_cents]).encode()).hexdigest()


def _telemetry(conn, key: str, method: str, status: int) -> None:
    conn.execute("INSERT INTO billing.request_telemetry (idempotency_key, http_method, status_code) VALUES (%s, %s, %s)",
                 (key, method, status))


def _emit(conn, event_type: str, object_id: str, payload: dict) -> None:
    seq = conn.execute("SELECT COALESCE(MAX(object_seq), 0) + 1 AS s FROM billing.events WHERE object_id = %s",
                       (object_id,)).fetchone()["s"]
    conn.execute("INSERT INTO billing.events (event_id, event_type, object_id, object_seq, payload_json) "
                 "VALUES (%s, %s, %s, %s, %s)",
                 (f"evt_{uuid.uuid4().hex[:16]}", event_type, object_id, seq, json.dumps(payload, sort_keys=True)))


def _money_back(conn, invoice_id: str, charge_id: str) -> int:
    """What the cardholder already got back on this charge: refunds that did not fail, and lost chargebacks."""
    return int(conn.execute(
        "SELECT (SELECT COALESCE(SUM(amount_cents), 0) FROM billing.refunds WHERE invoice_id = %s AND state <> 'failed') "
        "+ (SELECT COALESCE(SUM(amount_cents), 0) FROM billing.disputes WHERE charge_id = %s AND state = 'LOST') AS s",
        (invoice_id, charge_id)).fetchone()["s"])


def _refund_event(conn, refund: dict) -> None:
    _emit(conn, "refund.updated", refund["remote_refund_id"], {
        "refund_id": refund["remote_refund_id"], "idempotency_key": refund["idempotency_key"],
        "dispute_id": refund["dispute_id"], "invoice_id": refund["invoice_id"], "amount_cents": refund["amount_cents"],
        "state": refund["state"], "failure_reason": refund["failure_reason"], "channel": refund["channel"]})


@app.get("/health")
def health():
    with pool.connection() as conn:
        conn.execute("SELECT 1")
    return {"ok": True, "trusted_slip_keys": len(TRUSTED)}


@app.get("/refunds")
def get_refund(idempotency_key: str):
    with pool.connection() as conn:
        with conn.transaction():
            row = conn.execute(
                "SELECT remote_refund_id, dispute_id, invoice_id, amount_cents, fence_token, state, failure_reason "
                "FROM billing.refunds WHERE idempotency_key = %s", (idempotency_key,)).fetchone()
            _telemetry(conn, idempotency_key, "GET", 200 if row else 404)
    if not row:
        return problem(404, "not_found")
    return row


@app.get("/refunds/all")
def list_refunds():
    """For the merchant's nightly reconciliation (idea 7)."""
    with pool.connection() as conn:
        return {"refunds": conn.execute(
            "SELECT remote_refund_id, idempotency_key, dispute_id, invoice_id, amount_cents, state, failure_reason, "
            "channel FROM billing.refunds ORDER BY created_at").fetchall()}


@app.post("/refunds")
def create_refund(req: RefundReq, idempotency_key: str = Header("", alias="Idempotency-Key"),
                  x_fence_token: int = Header(..., alias="X-Fence-Token")):
    if not idempotency_key:
        return problem(400, "idempotency_key_missing")
    if req.amount_cents <= 0 or req.dispute_id.startswith("invalid-"):
        with pool.connection() as conn:
            with conn.transaction():
                _telemetry(conn, idempotency_key, "POST", 422)
        return problem(422, "invalid_dispute_or_amount")
    ok, why = check_slip(SignedSlip(req.slip_b64, req.slip_sig_hex, req.slip_pq_sig_hex), TRUSTED,
                         idempotency_key=idempotency_key, dispute_id=req.dispute_id, invoice_id=req.invoice_id,
                         amount_cents=req.amount_cents, blocks=req.slip_blocks, channel="api")
    if not ok:
        with pool.connection() as conn:
            with conn.transaction():
                _telemetry(conn, idempotency_key, "POST", 403)
        return problem(403, why)

    with pool.connection() as conn:
        with conn.transaction():
            conn.execute("INSERT INTO billing.refund_fences (idempotency_key, max_fence_token) VALUES (%s, 0) "
                         "ON CONFLICT (idempotency_key) DO NOTHING", (idempotency_key,))
            fence = conn.execute("SELECT max_fence_token FROM billing.refund_fences WHERE idempotency_key = %s "
                                 "FOR UPDATE", (idempotency_key,)).fetchone()["max_fence_token"]
            if x_fence_token < fence:
                _telemetry(conn, idempotency_key, "POST", 409)
                stale = f"stale_fence_token:{x_fence_token}<{fence}"
            else:
                stale = None
                conn.execute("UPDATE billing.refund_fences SET max_fence_token = %s WHERE idempotency_key = %s",
                             (x_fence_token, idempotency_key))
                existing = conn.execute("SELECT remote_refund_id, request_fingerprint, state FROM billing.refunds "
                                        "WHERE idempotency_key = %s", (idempotency_key,)).fetchone()
                if existing:
                    if existing["request_fingerprint"] != req.fingerprint():
                        _telemetry(conn, idempotency_key, "POST", 422)
                        return problem(422, "idempotency_key_reused", "this key was used for a different refund")
                    _telemetry(conn, idempotency_key, "POST", 200)
                    return {"remote_refund_id": existing["remote_refund_id"], "state": existing["state"],
                            "replayed": True}
                charge = conn.execute("SELECT charge_id, amount_cents, card_closed FROM billing.charges "
                                      "WHERE invoice_id = %s AND dispute_id = %s FOR UPDATE",
                                      (req.invoice_id, req.dispute_id)).fetchone()
                if charge is None:
                    _telemetry(conn, idempotency_key, "POST", 422)
                    return problem(422, "no_such_charge")
                if conn.execute("SELECT 1 FROM billing.disputes WHERE charge_id = %s AND state = 'OPEN'",
                                (charge["charge_id"],)).fetchone():
                    _telemetry(conn, idempotency_key, "POST", 422)
                    return problem(422, "charge_disputed", "a chargeback is in progress; refunding now would pay twice")
                refunded = _money_back(conn, req.invoice_id, charge["charge_id"])
                if refunded + req.amount_cents > charge["amount_cents"]:
                    _telemetry(conn, idempotency_key, "POST", 422)
                    return problem(422, "exceeds_charge", f"{refunded} already refunded of {charge['amount_cents']}")
                refund = {"remote_refund_id": f"rfnd_{uuid.uuid4().hex[:12]}", "idempotency_key": idempotency_key,
                          "dispute_id": req.dispute_id, "invoice_id": req.invoice_id, "amount_cents": req.amount_cents,
                          "state": "pending" if charge["card_closed"] else "succeeded", "failure_reason": None,
                          "channel": "api"}
                conn.execute(
                    "INSERT INTO billing.refunds (remote_refund_id, idempotency_key, request_fingerprint, dispute_id, "
                    "invoice_id, amount_cents, fence_token, state, channel) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'api')",
                    (refund["remote_refund_id"], idempotency_key, req.fingerprint(), req.dispute_id, req.invoice_id,
                     req.amount_cents, x_fence_token, refund["state"]))
                _refund_event(conn, refund)
                _telemetry(conn, idempotency_key, "POST", 200)
    if stale is not None:
        return problem(409, "stale_fence", stale)
    return {"remote_refund_id": refund["remote_refund_id"], "state": refund["state"], "replayed": False}


@app.get("/events")
def events(after: int = 0, limit: int = 100):
    with pool.connection() as conn:
        rows = conn.execute("SELECT seq, event_id, event_type, object_id, object_seq, payload_json FROM billing.events "
                            "WHERE seq > %s ORDER BY seq LIMIT %s", (after, limit)).fetchall()
    out = [{**r, "payload": json.loads(r.pop("payload_json"))} for r in rows]
    if FEED_CHAOS["duplicates"]:
        out = out + [dict(e) for e in out]
    if FEED_CHAOS["shuffle"]:
        random.Random(FEED_CHAOS["seed"] + after).shuffle(out)
    return {"events": out}


@app.get("/charges")
def charges(card_fingerprint: str | None = None, charge_id: str | None = None):
    """The merchant's own past charges on one card, for building dispute evidence (idea 27). Either the card's
    fingerprint, or a charge id (as a dispute names it): then the history of the card that charge was made on."""
    with pool.connection() as conn:
        if card_fingerprint is None and charge_id is not None:
            row = conn.execute("SELECT card_fingerprint FROM billing.charges WHERE charge_id = %s",
                               (charge_id,)).fetchone()
            if row is None:
                return problem(404, "no_such_charge")
            card_fingerprint = row["card_fingerprint"]
        if card_fingerprint is None:
            return problem(400, "give card_fingerprint or charge_id")
        return {"charges": conn.execute(
            "SELECT charge_id, invoice_id, dispute_id, amount_cents, card_fingerprint, ip_address, device_id, "
            "account_ref, settled_at, disputed, fraud_reported FROM billing.charges WHERE card_fingerprint = %s "
            "ORDER BY settled_at", (card_fingerprint,)).fetchall()}


# ---- Test-only controls: they exist only where BILLING_TEST_ENDPOINTS=1 is set. ----

def _test_only():
    if not TEST_ENDPOINTS:
        return problem(404, "not_found")
    return None


@app.get("/admin/telemetry")
def get_telemetry(idempotency_key: str):
    if (r := _test_only()) is not None:
        return r
    with pool.connection() as conn:
        one = lambda sql: conn.execute(sql, (idempotency_key,)).fetchone()["cnt"]  # noqa: E731
        return {
            "refund_count": one("SELECT count(*) AS cnt FROM billing.refunds WHERE idempotency_key = %s"),
            "get_count": one("SELECT count(*) AS cnt FROM billing.request_telemetry WHERE idempotency_key = %s "
                             "AND http_method = 'GET'"),
            "post_count": one("SELECT count(*) AS cnt FROM billing.request_telemetry WHERE idempotency_key = %s "
                              "AND http_method = 'POST'"),
            "conflict_409_count": one("SELECT count(*) AS cnt FROM billing.request_telemetry "
                                      "WHERE idempotency_key = %s AND status_code = 409"),
        }


@app.post("/admin/settle")
def settle():
    """Time passes: pending refunds settle. A refund to a closed card fails, as a real one would."""
    if (r := _test_only()) is not None:
        return r
    done = []
    with pool.connection() as conn:
        with conn.transaction():
            rows = conn.execute("SELECT r.*, c.card_closed FROM billing.refunds r JOIN billing.charges c "
                                "ON c.invoice_id = r.invoice_id WHERE r.state = 'pending' FOR UPDATE OF r").fetchall()
            for row in rows:
                state, reason = ("failed", "card_closed") if row["card_closed"] else ("succeeded", None)
                conn.execute("UPDATE billing.refunds SET state = %s, failure_reason = %s WHERE remote_refund_id = %s",
                             (state, reason, row["remote_refund_id"]))
                _refund_event(conn, {**row, "state": state, "failure_reason": reason})
                done.append({"refund_id": row["remote_refund_id"], "state": state})
    return {"settled": done}


class FailReq(BaseModel):
    refund_id: str
    reason: str = "account_closed"


@app.post("/admin/fail_refund")
def fail_refund(req: FailReq):
    """A refund that had succeeded comes back weeks later (the customer's account was closed)."""
    if (r := _test_only()) is not None:
        return r
    with pool.connection() as conn:
        with conn.transaction():
            row = conn.execute("UPDATE billing.refunds SET state = 'failed', failure_reason = %s "
                               "WHERE remote_refund_id = %s RETURNING *", (req.reason, req.refund_id)).fetchone()
            if row:
                _refund_event(conn, row)
    return {"ok": bool(row)}


class DisputeReq(BaseModel):
    invoice_id: str
    reason_code: str
    amount_cents: int


@app.post("/admin/dispute")
def open_dispute(req: DisputeReq):
    """The cardholder disputes a charge with their bank. The merchant's pre-dispute rules may refund at once."""
    if (r := _test_only()) is not None:
        return r
    with pool.connection() as conn:
        with conn.transaction():
            charge = conn.execute("SELECT * FROM billing.charges WHERE invoice_id = %s FOR UPDATE",
                                  (req.invoice_id,)).fetchone()
            ref = f"dp_{uuid.uuid4().hex[:12]}"
            rule = conn.execute("SELECT rule_id FROM billing.rdr_rules WHERE max_amount_cents >= %s "
                                "AND %s = ANY(reason_codes) LIMIT 1", (req.amount_cents, req.reason_code)).fetchone()
            amount = min(req.amount_cents, charge["amount_cents"] - _money_back(conn, req.invoice_id, charge["charge_id"]))
            state = "RDR_REFUNDED" if rule and amount > 0 else "OPEN"
            conn.execute("INSERT INTO billing.disputes (dispute_ref, charge_id, reason_code, amount_cents, state) "
                         "VALUES (%s, %s, %s, %s, %s)", (ref, charge["charge_id"], req.reason_code, max(amount, 1), state))
            conn.execute("UPDATE billing.charges SET disputed = true WHERE charge_id = %s", (charge["charge_id"],))
            if state == "RDR_REFUNDED":
                refund = {"remote_refund_id": f"rfnd_{uuid.uuid4().hex[:12]}", "idempotency_key": f"rdr:{ref}",
                          "dispute_id": charge["dispute_id"], "invoice_id": req.invoice_id, "amount_cents": amount,
                          "state": "succeeded", "failure_reason": None, "channel": "rdr"}
                conn.execute(
                    "INSERT INTO billing.refunds (remote_refund_id, idempotency_key, request_fingerprint, dispute_id, "
                    "invoice_id, amount_cents, fence_token, state, channel) VALUES (%s, %s, 'rdr', %s, %s, %s, 0, "
                    "'succeeded', 'rdr')", (refund["remote_refund_id"], refund["idempotency_key"],
                                            refund["dispute_id"], req.invoice_id, amount))
                _refund_event(conn, refund)
            _emit(conn, "dispute.updated", ref, {"dispute_ref": ref, "invoice_id": req.invoice_id,
                                                 "dispute_id": charge["dispute_id"], "amount_cents": max(amount, 1),
                                                 "reason_code": req.reason_code, "state": state,
                                                 "charge_id": charge["charge_id"]})
    return {"dispute_ref": ref, "state": state}


class CloseDisputeReq(BaseModel):
    dispute_ref: str
    outcome: str  # WON (merchant keeps the money) or LOST (the customer got it back through the chargeback)


@app.post("/admin/close_dispute")
def close_dispute(req: CloseDisputeReq):
    if (r := _test_only()) is not None:
        return r
    with pool.connection() as conn:
        with conn.transaction():
            row = conn.execute("UPDATE billing.disputes d SET state = %s FROM billing.charges c "
                               "WHERE d.dispute_ref = %s AND c.charge_id = d.charge_id AND d.state = 'OPEN' "
                               "RETURNING d.*, c.invoice_id, c.dispute_id", (req.outcome, req.dispute_ref)).fetchone()
            if row:
                _emit(conn, "dispute.updated", req.dispute_ref, {
                    "dispute_ref": req.dispute_ref, "invoice_id": row["invoice_id"], "dispute_id": row["dispute_id"],
                    "amount_cents": row["amount_cents"], "reason_code": row["reason_code"], "state": req.outcome,
                    "charge_id": row["charge_id"]})
    return {"ok": bool(row)}


class ChaosReq(BaseModel):
    duplicates: bool = False
    shuffle: bool = False
    seed: int = 0


@app.post("/admin/feed_chaos")
def feed_chaos(req: ChaosReq):
    if (r := _test_only()) is not None:
        return r
    FEED_CHAOS.update(req.model_dump())
    return FEED_CHAOS
