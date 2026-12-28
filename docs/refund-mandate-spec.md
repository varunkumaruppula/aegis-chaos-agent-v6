# Refund mandate, version 1 (`aegis.refund-mandate/1`)

A refund mandate lets a customer's own AI assistant ask a merchant for a refund, with proof that the customer
sent it. It is a working specification: `standards/refund_mandate.py` implements it and
`tests/test_v6_money.py` (test 43) checks it.

## Why

Shopping assistants increasingly act for customers. The Agent Payments Protocol (AP2), which Google donated to
the FIDO Alliance in April 2026, gives *payments* signed mandates: in version 0.2 a Checkout Mandate (the
assistant may buy this checkout) and a Payment Mandate (it may pay for it), each bound by hash to the merchant's
signed checkout, in SD-JWT format. Its specification covers dispute evidence, but there is no mandate for a
refund: a message from "the customer's assistant" asking for money back is just text, and a merchant cannot tell
a real request from a forged one. This specification fills that gap for refunds, with the same idea: the customer
signs what the assistant may ask for.

**A mandate proves who is asking. It never proves that money is owed.** A verified mandate becomes a support
ticket like any other; the merchant's own rules decide.

## The mandate

A JSON object with exactly these fields:

| Field | Type | Meaning |
|---|---|---|
| `type` | string | Always `aegis.refund-mandate/1` |
| `mandate_id` | string | Unique, chosen by the customer's assistant (`rm_` and 16 hex characters in the reference code) |
| `customer_ref` | string | The customer's account reference at this merchant |
| `merchant` | string | Which merchant this mandate is for; a mandate for another merchant is refused |
| `invoice_id` | string | The one invoice the refund is about |
| `max_refund_cents` | integer > 0 | The most the assistant may ask for, in cents |
| `reason` | string, at most 500 characters | The customer's reason, in their words |
| `shopper_agent` | string | Which assistant sends it (shown to people who review it) |
| `created_at`, `expires_at` | integers, Unix seconds | Valid from 5 minutes before `created_at` until `expires_at`, at most 7 days apart |

AP2 v0.2 terms, for orientation: this mandate is like an AP2 *open mandate* signed by the user (constraints the
agent must stay within), narrowed to one refund on one invoice; the customer's registered key plays the role of
the user's credential. A version for AP2 itself would be an SD-JWT with its own `vct` (for example
`mandate.refund.1`), bound by hash to the Checkout Receipt of the purchase, with the assistant's key in a `cnf`
claim for the Human Not Present case. docs/refund-mandate-proposal.md is that proposal, ready to send. AP2's
signed checkout uses ECDSA, not Ed25519, so that hashes of signed objects cannot be guessed; this version 1 signs
with Ed25519 and would follow AP2 there.

## Signing

1. Serialise the object as JSON with keys sorted, no spaces, UTF-8, no escaping of non-ASCII characters. With only
   strings and whole numbers, this is exactly the RFC 8785 (JSON Canonicalization Scheme) output.
2. Sign those bytes with the customer's Ed25519 key. Send the mandate and the hex signature.

The customer registers the public key with the merchant beforehand, through the merchant's own account settings
(`agent.customer_keys`; in this project an administrator writes that table, never the agent's app).

## Checks the merchant makes, in this order

1. `type` is `aegis.refund-mandate/1`; `merchant` is this merchant.
2. The time window: not before `created_at` minus 5 minutes, not after `expires_at`, and a lifetime of at most 7 days.
3. `max_refund_cents` is positive.
4. The signature verifies with the key registered for `customer_ref`.
5. The invoice belongs to `customer_ref`.
6. `mandate_id` was never used before (each mandate works once).

Any failure refuses the mandate with its reason (`mandate_signature_invalid`, `mandate_already_used`, and so on).

## What happens next

The merchant turns a verified mandate into a ticket on the `agent_mandate` channel: "Refund request sent by the
customer's assistant (...) for invoice ... Reason given: ... Amount asked: $X." From there it is an ordinary
ticket: the menu, the gate, the vault and the bank apply, and the amount asked is the one written. A mandate can
therefore never raise a refund above what the customer would get by writing the ticket themselves.

## Security notes

- Replay: one use per `mandate_id`, a short lifetime, and the merchant field.
- A stolen assistant: it can only ask, within `max_refund_cents`, for the one invoice, once.
- Not covered in version 1: revoking a key before expiry (the merchant can delete the registered key), and
  delegation chains (an assistant handing a mandate to another assistant).
