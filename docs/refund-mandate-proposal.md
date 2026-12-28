# Proposal: a Refund Mandate for AP2

Ready to send; not sent. AP2's specification is now developed by the FIDO Alliance's Payments Technical Working
Group (Google donated it in April 2026), which is open to FIDO members; the AP2 GitHub repository now takes
contributions to its samples and SDK only. So this text is written for that working group, with a short version
below for a public discussion. Sending it is the project owner's decision, under their own name.

## Short version (for a public discussion)

**Title:** A Refund Mandate: letting a shopping agent ask for money back, with proof the user sent it

AP2 v0.2 lets a user's agent prove it may buy (Checkout Mandate) and pay (Payment Mandate). The other direction
has no mandate: when the same agent asks the merchant for a refund, the merchant sees plain text and cannot tell
a real request from a forged one. We built and tested a refund mandate in a working refund system and would like
to propose it for AP2. In one sentence: **the user signs what their agent may ask for (one purchase, up to an
amount, once, before a date); the merchant checks the signature and then decides exactly as for any other
customer request, because a mandate proves who is asking, never that money is owed.**

## Full proposal (for the Payments Technical Working Group)

### The problem

Agents that buy will also ask for refunds: an item never arrived, arrived broken, was charged twice. Today such a
request reaches the merchant as a support message. The merchant either trusts it (a forged "agent" can then ask
for refunds on other people's orders) or treats it like any anonymous message (and loses the speed agents
promise). AP2 already solved the same problem for payments with mandates; refunds need the same.

### What we propose

A third mandate type, **Refund Mandate** (`vct`: `mandate.refund.1`), in the same SD-JWT format:

| Claim | Meaning |
|---|---|
| `checkout_hash` | The hash of the Checkout Receipt of the purchase the refund is about (binds it to one purchase) |
| `max_refund` | The most the agent may ask for, in the purchase's currency |
| `reason` | The user's reason, in their words (at most 500 characters) |
| `iat`, `exp` | Valid for at most 7 days |
| `jti` | Unique: the merchant accepts each Refund Mandate once |
| `cnf` | Human Not Present: the agent's key, which signs the closed request |

Open and closed forms work as in v0.2: the user signs an open Refund Mandate with constraints (this purchase, at
most this amount, until this date); the agent signs the closed request (the amount it asks for, within the
constraints). The merchant always receives the closed form.

### What the merchant does

1. Checks the signatures, the time window, that `checkout_hash` names one of its own receipts for this user, and
   that `jti` was never used.
2. Turns the request into an ordinary support case, marked as sent by the user's agent. Its own refund rules
   decide, exactly as if the user had typed the request. **A Refund Mandate can never get more than the user would
   get by asking themselves**: it removes doubt about who is asking, nothing else.
3. Answers with a signed Refund Receipt (granted, partly granted, refused, or sent to a person), so the agent and
   the user learn the outcome.

### Why this belongs in AP2

- Same building blocks: SD-JWT, `vct`, open and closed mandates, receipts bound by hash.
- It closes the loop that disputes otherwise close: a refund the merchant can grant quickly is a chargeback that
  never happens, and AP2's dispute evidence then also covers the refund request.
- It is small: one mandate type, one receipt, no new roles.

### Evidence from a working implementation

The reference code (aegis-chaos-agent, `standards/refund_mandate.py`, specification `docs/refund-mandate-spec.md`)
implements version 1 of this idea: JSON with sorted keys signed with the user's registered Ed25519 key, one use
per mandate id, a 7-day limit, and the verified request turned into an ordinary ticket. Its tests check a forged
signature, a replay, an expired mandate, a mandate for another merchant, and an invoice that is not the user's,
and that a mandate never raises a refund above what the same ticket typed by the user would get. Moving it to
AP2's format would mean SD-JWT instead of plain JSON, ECDSA instead of Ed25519 (as AP2 asks for signed checkouts),
the `checkout_hash` binding instead of an invoice id, and the `cnf` claim for the agent's key.

### Open questions for the group

1. Should a partial refund (a closed request for less than `max_refund`) consume the mandate, or may the agent ask
   again for the rest?
2. Should the Refund Receipt be required, or only recommended?
3. Should revoking an open Refund Mandate before `exp` be part of version 1?
