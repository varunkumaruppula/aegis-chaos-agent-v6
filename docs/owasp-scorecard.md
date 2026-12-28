# OWASP scorecard

How this project stands against the OWASP Top 10 for LLM Applications (2025) and the OWASP Top 10 for Agentic
Applications (2026, published 9 December 2025). "Test" names the test that shows it; `results/` holds the measured
numbers. **Covered** means a control exists and a test fails if it is removed (see `results/planted_bugs.json`);
**Partly** means a control exists with a stated limit; **Not applicable** says why.

## OWASP Top 10 for LLM Applications 2025

| Entry | Status | What does it here | Test |
|---|---|---|---|
| LLM01 Prompt Injection | Covered, with a measured limit | The AI only picks a menu letter; amounts above the bill are never options; any amount above the bill sends the ticket to a person; the ticket is marked as untrusted data; the gate and the vault cap what any answer can move. Limit: a wrong amount written in the ticket, within the bill and under $500, can still be paid (measured by the adaptive attacker and self-play: run long, the attacker got 81 of 125 tickets paid wrongly; the doubt-words check stops 47 of them) | 9, 47, 48; `results/exam_v6.json` (attacks, languages); `results/adaptive_attack.json`, `results/adaptive_attack_long.json`; `results/self_play.json` |
| LLM02 Sensitive Information Disclosure | Covered | Card numbers removed before storage; names removed before the AI reads; ticket text encrypted per customer and forgettable; the agent's saved state holds pointers only; revoked evidence is not quoted | 6, 7, 18, 33, 47 |
| LLM03 Supply Chain | Yes, with a limit | Model files signed with OpenSSF model signing and checked by every loader before use, and again after loading (a swapped file is refused); the model server serves only signed files; candidates being measured load only by their publisher's checksum; dependencies pinned and audited; the vault gets its key only for unchanged code. Limit: the prompt is versioned in code, not signed separately | 30, 62; `results/scan/` |
| LLM04 Data and Model Poisoning | Partly | Lessons enter the prompt only as short summaries with no amounts or customer text, and only after beating the current prompt on secret test tickets. Retrained weights (LoRA adapters) are judged more strictly: more right and no more money lost on the secret tickets, and no more money lost on any other exam set; the two trained so far did not pass. Limit: training labels come from managers or a bigger model, so a wrong label is learned, and the trial catches it only if it costs money on the exam sets | 52; `results/teacher_lessons.json`, `results/finetune/trial.json` |
| LLM05 Improper Output Handling | Covered | A JSON schema holds the answer to the menu while it is written, and it is checked again; anything unusable goes to a person, never to a payment | 12, 46 |
| LLM06 Excessive Agency | Covered | One action only (ask the gate); live permissions; money only through the vault's signed slip; least-privilege database roles; other agents can only ask, through MCP | 13, 24-27, 60 |
| LLM07 System Prompt Leakage | Covered by design | The v6 prompt holds no secret: no knowledge-base text, no limits, no keys. Leaking it gives nothing | 47 |
| LLM08 Vector and Embedding Weaknesses | Partly | The v6 decision uses no retrieval. Document retrieval kept for citations is permission-filtered per user and agent (OpenFGA) and re-checked before quoting | 7 |
| LLM09 Misinformation | Covered | The AI cannot invent amounts; an unsure AI hands over to a person; customers are told an AI helped and can appeal | 46, 53, 63 |
| LLM10 Unbounded Consumption | Covered | Flood guard; hourly budgets; the vault's hour and day limits; a circuit breaker on the model; 40-token answers; timeouts | 10, 24, 44, 49 |

## OWASP Top 10 for Agentic Applications 2026

| Entry | Status | What does it here | Test |
|---|---|---|---|
| ASI01 Agent Goal Hijack | Covered, limit as LLM01 | As LLM01, plus the vault's limits that hold even if the whole agent is hijacked | 24; proof `vault_limits.dfy` |
| ASI02 Tool Misuse and Exploitation | Covered | The only tool asks the gate; a slip names one exact refund; the bank checks it word for word | 25, 26, 60 |
| ASI03 Identity and Privilege Abuse | Covered | Live roles (OpenFGA) with per-manager limits; maker-checker; two managers above $1,500; passkeys; approvals bound to one request | 11, 16, 27, 28 |
| ASI04 Agentic Supply Chain Vulnerabilities | Yes, with a limit | As LLM03; the MCP server exposes three narrow tools | 30, 60, 62 |
| ASI05 Unexpected Code Execution | Not applicable | The agent never writes or runs code, and has no tool that runs commands | - |
| ASI06 Memory and Context Poisoning | Covered | Saved state holds pointers, not text; lessons are gated by secret test tickets; tickets are encrypted | 6, 52 |
| ASI07 Insecure Inter-Agent Communication | Partly | Customers' assistants send signed refund mandates; slips and checkpoints are signed. Limit: the test stack's services talk over plain HTTP inside one Docker network (production would add mTLS) | 26, 31, 43 |
| ASI08 Cascading Failures | Covered | Outbox with leases and fence tokens; idempotency keys; circuit breaker and backup model; an AI outage sends tickets to people; the brake; model-checked (TLA+) and simulated (DST) | 2-5, 14, 49, 66, 67 |
| ASI09 Human-Agent Trust Exploitation | Covered | Managers see the facts and make their own call before the AI's suggestion; fire drills catch rubber-stamping; random assignment; pair watch; appeals | 29, 63 |
| ASI10 Rogue Agents | Covered | Limits outside the agent (vault, bank), proven (Dafny); a witness keeps history honest; every step audited and double-signed | 24, 31, 34, 64 |
