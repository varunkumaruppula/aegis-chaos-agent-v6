"""Compelling Evidence 3.0 packets (idea 27).

When a cardholder says "I did not make this purchase" (Visa dispute condition 10.4, card-absent fraud), the
merchant can win by showing earlier purchases by the same person. Visa's Compelling Evidence 3.0 rules, as
used here:
- at least two earlier transactions on the same card, made 120 to 365 days before the disputed one,
- neither of them disputed or reported as fraud,
- each matching the disputed transaction on at least two of: IP address, device id, shipping address,
  account (login) id, where at least one of the two is the IP address or the device id.
This module finds such transactions in the merchant's own history and builds the packet for a person to send.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

ELEMENTS = ("ip_address", "device_id", "shipping_address", "account_ref")
STRONG = ("ip_address", "device_id")


@dataclass(frozen=True)
class Packet:
    qualifies: bool
    reason: str
    prior: tuple[dict[str, Any], ...] = ()

    def summary(self) -> str:
        if not self.qualifies:
            return f"Compelling Evidence 3.0 does not apply: {self.reason}"
        lines = [f"Compelling Evidence 3.0: {len(self.prior)} earlier undisputed purchases by the same customer"]
        for p in self.prior:
            lines.append(f"- {p['charge_id']} on {p['settled_at']}: matches on {', '.join(p['matches'])}")
        return "\n".join(lines)


def _when(value: Any) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromisoformat(str(value))


def matching_elements(disputed: dict[str, Any], prior: dict[str, Any]) -> list[str]:
    return [e for e in ELEMENTS if disputed.get(e) and disputed.get(e) == prior.get(e)]


def build_packet(disputed: dict[str, Any], history: list[dict[str, Any]]) -> Packet:
    """disputed and history rows: charge_id, card_fingerprint, settled_at and the four data elements."""
    when = _when(disputed["settled_at"])
    good = []
    for prior in history:
        if prior["charge_id"] == disputed["charge_id"] or prior.get("card_fingerprint") != disputed.get("card_fingerprint"):
            continue
        age = (when - _when(prior["settled_at"])).days
        if not 120 <= age <= 365 or prior.get("disputed") or prior.get("fraud_reported"):
            continue
        matches = matching_elements(disputed, prior)
        if len(matches) >= 2 and any(m in STRONG for m in matches):
            good.append({"charge_id": prior["charge_id"], "settled_at": str(prior["settled_at"])[:10],
                         "matches": matches, "age_days": age})
    if len(good) < 2:
        return Packet(False, f"found {len(good)} qualifying earlier purchases, 2 are needed")
    return Packet(True, "ok", tuple(good[:2]))
