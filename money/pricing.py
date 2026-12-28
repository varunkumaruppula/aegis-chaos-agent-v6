"""The price of every "no" (idea 25).

Refusing a refund is not free. The customer may dispute the charge with their bank (the merchant then usually
loses the amount anyway, plus a dispute fee and the work of answering), and may stop buying. This module puts a
number on each refusal so a person sees what saying no is likely to cost next to what paying costs.

Every number is an input, with a default for illustration only. Put in your own: your processor's dispute fee,
your own dispute and win rates from your data, your own customer values. docs/pricing-sources.md lists where
the defaults come from.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Prices:
    dispute_fee_cents: int = 1_500          # Stripe US: $15 when a dispute arrives, win or lose (docs/pricing-sources.md)
    counter_fee_cents: int = 1_500          # Stripe US since June 2025: $15 to fight it, returned if you win
    handling_cost_cents: int = 2_500        # staff time to answer one dispute
    review_cost_cents: int = 400            # staff time for one person-queue review
    p_dispute_after_no: float = 0.15        # share of refused customers who then dispute (measure yours)
    p_win_dispute: float = 0.30             # share of disputes the merchant wins (measure yours)
    p_customer_leaves_after_no: float = 0.20
    customer_future_value_cents: int = 6_000


@dataclass(frozen=True)
class Quote:
    pay_cents: int
    no_cents: int
    cheaper: str

    def line(self) -> str:
        return (f"Paying costs about ${self.pay_cents / 100:,.2f}; saying no costs about ${self.no_cents / 100:,.2f} "
                f"on average. Cheaper: {self.cheaper}.")


def price(amount_cents: int, p: Prices = Prices(), *, owed_probability: float = 0.5) -> Quote:
    """Expected cost of paying versus refusing one refund of amount_cents.

    owed_probability: how likely the customer is right (from the AI's confidence, or 0.5 when unknown). When
    the customer is not owed the money, paying loses the amount; when they are, refusing invites a dispute."""
    pay = amount_cents * (1 - owed_probability)  # money paid that was not owed
    lose_dispute = amount_cents * (1 - p.p_win_dispute)
    counter = p.counter_fee_cents * (1 - p.p_win_dispute)
    dispute = p.p_dispute_after_no * (lose_dispute + p.dispute_fee_cents + counter + p.handling_cost_cents)
    churn = p.p_customer_leaves_after_no * p.customer_future_value_cents
    no = owed_probability * (dispute + churn) + p.review_cost_cents
    return Quote(round(pay), round(no), "pay" if pay < no else "say no")
