"""Card numbers stopped at the door (idea 5).

v5 kept card numbers out of the agent's saved memory, but the full ticket, card number and expiry date
included, was still stored as plain text and sent to the AI. Now the ticket is cleaned before it is stored:
a card number becomes "[card ending 1111]", and expiry dates and security codes are removed.

A long digit run only counts as a card number if it passes the Luhn check, so order numbers and the like stay.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_CARD_CANDIDATE = re.compile(r"(?<![\d])(?:\d[ -]?){12,18}\d(?![\d])")
_EXPIRY = re.compile(r"\b(?:exp(?:iry|iration|ires)?|valid\s+thru|good\s+thru)\b\.?[:\s]*\d{1,2}\s*[/-]\s*\d{2,4}",
                     re.IGNORECASE)
_SECURITY_CODE = re.compile(r"\b(?:cvv2?|cvc2?|cid|security\s+code)\b[:\s#]*\d{3,4}", re.IGNORECASE)


@dataclass(frozen=True)
class Finding:
    kind: str  # "card_number" | "expiry" | "security_code"
    last4: str | None = None


def luhn_ok(digits: str) -> bool:
    total, double = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if double:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
        double = not double
    return total % 10 == 0


def _card_numbers(text: str) -> list[re.Match]:
    found = []
    for m in _CARD_CANDIDATE.finditer(text):
        digits = re.sub(r"[ -]", "", m.group(0))
        if 13 <= len(digits) <= 19 and luhn_ok(digits):
            found.append(m)
    return found


def redact(text: str) -> tuple[str, list[Finding]]:
    """The text with card data removed, and what was removed."""
    findings: list[Finding] = []
    out, last = [], 0
    for m in _card_numbers(text):
        digits = re.sub(r"[ -]", "", m.group(0))
        findings.append(Finding("card_number", digits[-4:]))
        out.append(text[last:m.start()])
        out.append(f"[card ending {digits[-4:]}]")
        last = m.end()
    out.append(text[last:])
    cleaned = "".join(out)

    def _drop(kind: str, label: str):
        def repl(_m):
            findings.append(Finding(kind))
            return label
        return repl

    cleaned = _EXPIRY.sub(_drop("expiry", "[expiry removed]"), cleaned)
    cleaned = _SECURITY_CODE.sub(_drop("security_code", "[security code removed]"), cleaned)
    return cleaned, findings


def contains_card_number(text: str) -> bool:
    """For sweeps of stored data: true if any Luhn-valid card number is in the text."""
    return bool(_card_numbers(text))
