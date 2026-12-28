"""When the AI is not sure, a person decides (idea 18): a threshold with a statistical guarantee.

The AI's confidence in its menu choice is the probability it gave that letter (exam/record_confidence.py).
Below a threshold, the ticket goes to a person instead of being paid. The threshold is chosen by Learn-then-Test
(Angelopoulos, Bates, Candes, Jordan and Lei, 2021) on tickets with known answers (the practice set's
calibration half):

    risk(threshold) = share of tickets that would be paid automatically AND wrong (money lost).

Thresholds are tested from the most careful one downwards. For each, an exact binomial test asks whether its
risk could still be above alpha; the walk stops at the first threshold that cannot be shown safe, and the last
safe one is kept. Guarantee: with probability at least 1 - delta, the chosen threshold's true risk is at most
alpha, as long as future tickets are like the calibration tickets (that is the condition, and it is checked on
the practice set's other half and on the exam sets in results/conformal.json, not assumed).
"""
from __future__ import annotations

import math
from dataclasses import dataclass


def binom_cdf(k: int, n: int, p: float) -> float:
    """P(X <= k) for X ~ Binomial(n, p), exact."""
    return sum(math.comb(n, i) * p**i * (1 - p) ** (n - i) for i in range(0, k + 1))


@dataclass(frozen=True)
class Scored:
    confidence: float   # the probability of the chosen letter
    is_refund: bool     # the gate would pay the chosen letter automatically (no manager, no person)
    wrong: bool         # and it would be the wrong amount (or any amount when nothing is owed): money lost


def risk(items: list[Scored], threshold: float) -> tuple[int, int]:
    """(tickets that would lose money, tickets paid automatically) at this threshold."""
    auto = [s for s in items if s.is_refund and s.confidence >= threshold]
    return sum(s.wrong for s in auto), len(auto)


def learn_then_test(items: list[Scored], *, alpha: float = 0.02, delta: float = 0.1,
                    grid: list[float] | None = None) -> float | None:
    """The lowest threshold shown safe, or None if even the most careful one cannot be (then: always a person)."""
    grid = sorted(grid or [round(0.30 + 0.01 * i, 2) for i in range(70)], reverse=True)
    n = len(items)
    chosen = None
    for threshold in grid:
        lost, _ = risk(items, threshold)
        if binom_cdf(lost, n, alpha) > delta:
            break
        chosen = threshold
    return chosen


def report(items: list[Scored], threshold: float | None) -> dict[str, float | int]:
    if threshold is None:
        return {"threshold": None, "tickets": len(items), "paid_automatically": 0, "lost": 0, "risk": 0.0}
    lost, auto = risk(items, threshold)
    return {"threshold": threshold, "tickets": len(items), "paid_automatically": auto, "lost": lost,
            "risk": round(lost / len(items), 4), "automation": round(auto / len(items), 3)}
