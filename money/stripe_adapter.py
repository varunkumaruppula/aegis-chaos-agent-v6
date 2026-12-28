"""What it takes to put Stripe where the bank stand-in is (idea 7). Written and unit-tested, never run against
Stripe: that needs a Stripe account, which this project does not have.

- A refund request: POST /v1/refunds with the charge or payment intent, the amount, and the request's own key in
  the Idempotency-Key header (Stripe pays at most once per key, as the stand-in does).
- Stripe's refund statuses mapped onto the agent's: pending and requires_action wait; succeeded is paid; failed
  and canceled mean no money reached the customer (Stripe: a closed card can send a refund back as failed later).
- Webhooks: the Stripe-Signature header is checked the way Stripe's official libraries do it (an HMAC-SHA256 of
  "<t>.<raw body>" with the endpoint's secret, any matching v1 entry, timestamps older than 5 minutes refused,
  unknown and unsigned entries ignored). In production, prefer the official SDK's construct_event.
- Events mapped onto the bank feed format money/bank_events.py already reads, so the rest of the agent is unchanged.

Not covered: Stripe's thin events (v2), Connect accounts, and refunds needing customer action.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

API = "https://api.stripe.com/v1"
TOLERANCE_SECONDS = 300
STATUS = {"pending": "pending", "requires_action": "pending", "succeeded": "succeeded", "failed": "failed",
          "canceled": "failed"}


class WebhookRejected(ValueError):
    pass


def refund_request(*, charge_or_payment_intent: str, amount_cents: int, idempotency_key: str, dispute_id: str,
                   invoice_id: str, secret_key: str) -> dict[str, Any]:
    """The HTTP request to make. Kept as data, so it can be checked without calling Stripe."""
    field = "payment_intent" if charge_or_payment_intent.startswith("pi_") else "charge"
    return {
        "method": "POST", "url": f"{API}/refunds",
        "headers": {"Authorization": f"Bearer {secret_key}", "Idempotency-Key": idempotency_key},
        "form": {field: charge_or_payment_intent, "amount": str(amount_cents), "reason": "requested_by_customer",
                 "metadata[aegis_idempotency_key]": idempotency_key, "metadata[dispute_id]": dispute_id,
                 "metadata[invoice_id]": invoice_id},
    }


def verify_webhook(payload: bytes, header: str, secret: str, *, now: int | None = None) -> dict[str, Any]:
    parts = [p.split("=", 1) for p in header.split(",") if "=" in p]
    stamps = [v for k, v in parts if k.strip() == "t"]
    signatures = [v.strip() for k, v in parts if k.strip() == "v1"]
    if len(stamps) != 1 or not signatures:
        raise WebhookRejected("header needs one t and at least one v1")
    try:
        stamp = int(stamps[0])
    except ValueError:
        raise WebhookRejected("bad timestamp") from None
    now = int(time.time()) if now is None else now
    if abs(now - stamp) > TOLERANCE_SECONDS:
        raise WebhookRejected("timestamp outside the tolerance")
    expected = hmac.new(secret.encode(), f"{stamp}.".encode() + payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, s) for s in signatures):
        raise WebhookRejected("no v1 signature matches")
    return json.loads(payload)


def sign_for_tests(payload: bytes, secret: str, stamp: int) -> str:
    return f"t={stamp},v1=" + hmac.new(secret.encode(), f"{stamp}.".encode() + payload, hashlib.sha256).hexdigest()


def to_bank_event(event: dict[str, Any], seq: int) -> dict[str, Any] | None:
    """A Stripe event as the agent's bank feed event, or None for events the agent does not need."""
    obj = event["data"]["object"]
    meta = obj.get("metadata") or {}
    if event["type"] in ("refund.created", "refund.updated", "refund.failed"):
        return {"seq": seq, "event_id": event["id"], "event_type": "refund.updated", "object_id": obj["id"],
                "object_seq": int(event["created"]),
                "payload": {"refund_id": obj["id"], "idempotency_key": meta.get("aegis_idempotency_key", ""),
                            "dispute_id": meta.get("dispute_id", ""), "invoice_id": meta.get("invoice_id", ""),
                            "amount_cents": obj["amount"], "state": STATUS.get(obj["status"], "pending"),
                            "failure_reason": obj.get("failure_reason"), "channel": "api"}}
    if event["type"].startswith("charge.dispute."):
        state = {"won": "WON", "lost": "LOST"}.get(obj["status"], "OPEN")
        return {"seq": seq, "event_id": event["id"], "event_type": "dispute.updated", "object_id": obj["id"],
                "object_seq": int(event["created"]),
                "payload": {"dispute_ref": obj["id"], "invoice_id": meta.get("invoice_id", ""),
                            "dispute_id": meta.get("dispute_id", ""), "amount_cents": obj["amount"],
                            "reason_code": obj.get("reason", "unknown"), "state": state}}
    return None
