# AIUC-1 map

AIUC-1 is a certification standard for AI agents from the Artificial Intelligence Underwriting Company, organised in
six domains: A. Data & Privacy, B. Security, C. Safety, D. Reliability, E. Accountability, F. Society. Its
requirements are revised every quarter; the current release when this map was written is Q4 2026 (15 October
2026). This map works at the level of the domains and the risks the standard names for each. Mapping to individual
requirement numbers needs the official text (standard.aiuc-1.com) and, for certification, an accredited auditor
and AIUC's own adversarial testing. Nothing here claims certification.

| Domain (risks AIUC-1 lists) | What this project has | Evidence |
|---|---|---|
| **A. Data & Privacy** (data leaks, PII protection, IP) | Card numbers removed at intake; names kept from the AI; per-customer encryption and crypto-shredding; pointer-only agent memory; least-privilege database roles; documents filtered by live permissions | Tests 6, 7, 13, 18, 33, 47 |
| **B. Security** (prompt injection, jailbreaks, unauthorised actions) | Menu with no free amounts; untrusted-data marking; gate; vault slips the bank checks; key only for measured vault code; double signatures (Ed25519 + ML-DSA); adaptive and self-play attackers measured | Tests 24-26, 30, 34, 47; `results/adaptive_attack.json`, `results/self_play.json`, `results/exam_v6.json` |
| **C. Safety** (harmful outputs, red-teaming, human oversight) | Every "no" and every unsure answer goes to a person; managers sign above $500, two above $1,500; facts shown before the AI's suggestion; fire drills; random assignment; pair watch; a brake | Tests 27-29, 32, 46, 53, 63 |
| **D. Reliability** (hallucinations, tool calls, agent reliability) | The AI cannot invent an amount; schema-held answers re-checked; confidence threshold with a statistical guarantee; backup model and circuit breaker; outbox with fences; reconciliation; proofs and model checking | Tests 46, 49, 53, 38, 64-67; `results/conformal.json` |
| **E. Accountability** (incident response, logging, governance) | Hash-linked, double-signed audit log, witnessed from outside; reconciliation reports; process mining; plain-English rules checked against the code; rule-change report; model risk file; control room | Tests 17, 31, 58, 61; `docs/model-risk-file.md`; `docs/control-room.html` |
| **F. Society** (cyber misuse, catastrophic risk) | Narrow scope (refunds only, back to the original card); name-swap fairness measured; customers told an AI helped and can appeal; Regulation Z clocks for the card-issuer version | Tests 56, 63; `results/exam_v6.json` (names) |

Known gaps against a real AIUC-1 audit: no third-party adversarial testing; no incident-response runbook beyond
the brake and the person queue; no SOC 2 controls around the infrastructure itself.
