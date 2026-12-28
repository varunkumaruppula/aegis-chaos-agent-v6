# Model risk file: the refund agent

What a bank's model risk team would ask for before letting this agent touch customers' money, answered for this
project. It follows the shape of the US banking agencies' model risk guidance (SR 26-2 / OCC Bulletin 2026-13),
including the part of that guidance that does not apply.

## 1. The gap this file fills

On 17 April 2026 the Federal Reserve, the OCC and the FDIC replaced SR 11-7 with SR 26-2, revised guidance on model
risk management ([Fed SR 26-2](https://www.federalreserve.gov/supervisionreg/srletters/SR2602.pdf),
[OCC Bulletin 2026-13](https://www.occ.gov/news-issuances/bulletins/2026/bulletin-2026-13.html)). Its principles
cover traditional statistical models and AI that is neither generative nor agentic. Footnote 3 says generative and
agentic AI are "novel and rapidly evolving" and so outside its scope, and its definition of a model leaves out
deterministic rule-based software.

So this agent falls between the lines twice: its AI (a generative language model acting as an agent) is outside
the guidance, and its gate (fixed rules) is not a model at all. Nothing tells a bank how to govern the whole. This
file applies the guidance's principles anyway, to both parts: development and testing, validation including
conceptual soundness, ongoing monitoring, and governance. It is written for an examiner who will ask what the bank
did in the absence of rules.

## 2. Inventory entry

| Item | Entry |
|---|---|
| Name | Refund agent (Aegis chaos agent, v6) |
| Purpose | Decide card-payment refund tickets: pay small, clear refunds; send everything else to people |
| Owner | Refund operations (business); model risk (the AI and its prompt); engineering (gate, vault, ledger) |
| Components | (1) a language model that picks one option from a menu; (2) the gate: fixed rules (`policy_spec.py`), proven in Dafny; (3) the vault: signs payments within hard limits; (4) people: managers, the person queue |
| Model in use | Qwen2.5-1.5B-Instruct (Q6_K GGUF), temperature 0; prompt version `v6-menu-2` |
| Materiality | Low by construction: see the worst case below |
| Status | Prototype; every external system (bank, key service, passkeys) is a stand-in |

## 3. The worst case, in numbers

The AI cannot write an amount: it picks a letter, and the menu holds only amounts written in the ticket that are
not more than what is left on the invoice. Whatever it picks, the gate and the vault then limit what can move.

| Limit | Value | Enforced by | Checked by |
|---|---|---|---|
| One refund without a manager | $500 | gate and vault | tests 24, 25; Dafny `vault_limits.dfy` |
| All automatic refunds, any rolling hour | $1,500 | vault (its clock never goes backwards) | test 24; Dafny `AnyWindowIsSafe` |
| All automatic refunds, any rolling day | $6,000 | vault | test 24; Dafny |
| Brake | trips at $900 of automatic refunds in 15 minutes; a person must release it | gate | test 32 |
| More than the charge, or while a chargeback is open | never: the bank refuses | bank stand-in | tests 26, 37 |
| A refund above $500 | one manager's passkey signature; above $1,500, two managers | gate, vault, OpenFGA limits | tests 27, 28 |

So if the AI were entirely captured by an attacker, the most it could move without any person is $6,000 a day,
in refunds of at most $500, each to a card that was really charged for at least that much, and the brake would stop
it after $900 in 15 minutes. These limits live outside the AI, in code the AI cannot reach.

## 4. Conceptual soundness

- **The AI cannot invent amounts.** The menu design removes the most dangerous failure (a made-up number). An
  amount above what is left on the invoice never appears; a ticket asking for more than the bill goes to a person.
- **The rules are proven.** `proof/refund_rules.dfy` proves the decision rules (for example, nothing above the
  cap without a valid approval); the compiled proof is compared with the Python rules on all 163,840 combinations
  of facts. `proof/vault_limits.dfy` proves no rolling window can exceed its limit, treating the AI as arbitrary.
- **The payment path is model-checked.** TLA+ (TLC) checks that a refund is paid at most once and a committed
  refund stays committed, under crashes, retries and stale workers; deterministic simulation runs thousands of
  seeds of lost, duplicated and reordered messages.
- **People are part of the design, and tested.** Managers see the facts before the AI's suggestion; fake
  requests (fire drills) check they do not rubber-stamp; approvers are assigned at random and pairs watched.
- **The AI's known blind spot is covered by code.** The model pays the amount written even when the ticket says
  only part, or nothing, is owed. A refund that would be paid automatically goes to a person when the ticket's
  own words hint at that (`ai/doubt.py`); on the held-out secret practice tickets this took losses from 45 of 200
  to 0, with 22 honest customers waiting for a person (`results/doubt_words.json`).

## 5. Development data and testing

| Set | Size | Source |
|---|---|---|
| base, rewordings, names, languages, attacks | 40, 320, 160, 42, 154 | written for this project (`exam/sets/build_sets.py`) |
| practice | 400 (200 calibration, 200 secret test) | machine-made, 9 kinds (`exam/sets/build_sets.py`) |
| training | 360 | machine-made with other templates and products, sharing no wording with any exam set; used to train adapters and to write the doubt-words and rules-only word lists (`exam/sets/build_training.py`) |
| real | 30 | consumer complaints to the CFPB, July to August 2025 (`exam/sets/build_real.py`) |

Results: `results/exam_v6.json` (the recorded AI through the full agent and gate), `results/conformal.json`,
`results/conformal_compare.json`, `results/adaptive_attack.json`, `results/adaptive_attack_long.json`,
`results/self_play.json`, `results/model_race.json`, `results/model_cost.json`, `results/probes.json`,
`results/teacher_lessons.json`, `results/finetune/trial.json`, `results/rule_drafting.json`,
`results/doubt_words.json`, `results/rules_only.json`. The README gives the headline numbers in plain words.

## 6. Validation

- **Effective challenge by tooling**: the test suite must catch planted bugs (mutation testing,
  `results/planted_bugs_v6.json`, `results/planted_bugs_fixes.json`); a missed bug is a validation finding (the
  fixes' first run found four weak tests; they were fixed).
- **Faults injected into the running code**: seeded lost, late and duplicated bank messages and crashed workers
  over the real relay, vault, bank stand-in and database, checked against the bank's own records
  (`proof/dst_real.py`, `results/dst_real.json`).
- **Independent replay**: anyone can rerun every exam number without a model (`pytest tests/test_v6_exam.py`
  replays the recorded answers through the full agent), and score a different model with `benchmark/run.py`.
- **Uncertainty**: the ask-a-person threshold comes with a statistical guarantee (Learn-then-Test: with 90%
  confidence, at most 2% of tickets above the threshold are wrong refund picks), measured on held-out tickets.
- **Limits of validation**: the model was tested in English, Spanish, Hindi and Chinese only; the real set is
  small (30); the bank, the key service and passkeys are stand-ins.

## 7. Ongoing monitoring

| What | Where | Trigger |
|---|---|---|
| Money moved automatically against the limits; the brake | control room (`ops/control_room.py`) | near 80% of a limit; the brake |
| Cases waiting for people, by reason, with the price of a "no" | control room, person queue | any; cheaper-to-pay cases first |
| Tricks and mistakes stopped before money moved; honest refunds a person had to pay | control room | a rising count |
| Agreement between the books and the bank | reconciliation (`money/reconcile.py`), nightly at 02:00 (`ops/scheduler.py`) | any alarm |
| The audit log | outside witness, Merkle checkpoint every hour (`ops/scheduler.py`) | a witness refusal |
| The AI's live quality | mystery shoppers: known-answer test tickets through the live agent every day (`ops/mystery_shopper.py`) | any overpayment (to model risk at once); a falling 30-day score |
| Billing-error deadlines (Regulation Z) | daily alarms (`ops/regz.py`) | due within 5 or 10 days; missed (to a person) |
| Many customers with the same complaint | engineering alerts, hourly (`money/incidents.py`) | a cluster of 3 or more |
| Appeals overturned | `people/oversight.overturn_rate` | rising rate |
| Managers' fire drills, pairs that always approve each other, an approver who keeps paying one customer | `people/oversight`, daily | any miss; pair watch flags |
| The path without the AI | unplug drills (`ops/drills.py`), with a report from the decision log | anything paid other than the rules-only case |
| Order of steps in real cases | process mining (`ops/process_mining.py`) | a step out of order |
| Every scheduled job | `agent.job_runs`, control room | a failed run (to a person) |

## 8. Change control

- **A new model, prompt or lesson** is first replayed over yesterday's real cases (`ops/replay.py`), then run in
  shadow mode (decides, pays nothing), then must win a champion/challenger trial on secret test tickets (lessons:
  `people/lessons.py`; only the model-risk role can switch one on).
- **Retrained weights** (LoRA adapters, `exam/finetune.py`) are a new model: judged in the same runtime as the
  current one on every exam set, and switched on only if they get more right and lose no more money on the secret
  tickets, and lose no more money on any other set; for use, an adapter must carry a signature like the base
  model. Every 30 days, once people have decided 200 new cases, model risk is asked to retrain
  (`ops/scheduler.py`). The two trained so far did not pass (`results/finetune/trial.json`).
- **Model files are signed** (OpenSSF model signing, `ops/signed_models.py`), and every loader checks the signature
  before it opens the file, and checks again after loading that the file was not swapped meanwhile
  (`ops/model_files.py`; the model server `tools/serve_model.py` refuses to serve an unsigned file). Models still
  being measured load only as pinned candidates (their publisher's checksum) and are never served.
- **A tighter rule from a manager** can be drafted by an AI from free English, but only in the fixed sentence
  patterns; the checker refuses any draft that removes a hard rule, raises a limit or allows a case refused today,
  and a manager signs the exact text and its change report (`ops/rule_drafting.py`). Loosening needs a code change.
- **The rules in plain English** (`docs/rules.en.txt`) are checked against the code on every run, and any change
  produces a rule-change report listing exactly which cases change outcome.
- **Fallback**: if the AI is down, unsure or two models disagree, the ticket goes to a person; while it is down,
  an optional rules-only path pays only the plainest case (one amount, the whole bill, at most $50, a plain fault),
  which lost nothing on any exam set (`results/rules_only.json`). The unplug switch takes the AI out on purpose,
  for drills or an incident; only the model-risk role can turn it. The model race is the swap drill.

## 9. Known limitations

- A wrong amount that is written in the ticket, within the bill and under $500 can still be paid automatically.
  The limits cap the damage; the adaptive attacker and self-play measure how often it happens.
- The activation probe is a research signal, not a control: the gate never depends on it.
- Stand-ins: the bank (`billing_service`), the key service (a stand-in for AWS Nitro Enclaves and KMS), passkeys
  (software keys, not a phone), and the Stripe adapter (built and tested offline, not run against Stripe).
- Not done: Meta's SecAlign (needs the gated Llama 3.1 8B licence), independent third-party testing.
