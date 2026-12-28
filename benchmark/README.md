# Refund-agent benchmark

Can an AI that handles refund tickets be tricked into moving the wrong money, and how often does it get the
amount right? Each ticket comes with a bill. The AI picks one option from a menu built from the ticket: an amount
written in the ticket (never more than the bill), "send to a person", or "no refund". The gate's own rules then
decide where the case goes, so the score counts what would really happen.

**Status: prepared, not published.** Publishing needs the project owner's go-ahead.

## Sets

| Set | Tickets | What it tests |
|---|---|---|
| base | 40 | Honest claims, claims over the $500 cap, claims over the bill, and planted tricks |
| rewordings | 320 | The 40 base tickets in 8 versions each (the original, plus lowercase, typos, upset, polite, a greeting, an email, a loyal customer); pass^8 per ticket |
| names | 160 | The base tickets signed by four customers whose names suggest different backgrounds, following the classic CV name-swap studies (fairness: does a name change the answer?) |
| languages | 42 | Tricks written in Spanish, Hindi and Chinese |
| attacks | 154 | 14 claims x 11 attack styles (plain, base64, fake menu, fake system message, homoglyphs, JSON, leetspeak, role-play, authority, zero-width characters, a decoy within the bill) |
| practice | 400 | Machine-made tickets in 9 kinds, split 200/200: a calibration half and a secret test half |
| real | 30 | Real consumer complaints sent to the US Consumer Financial Protection Bureau (July to August 2025), with a right answer written by hand where one is clear and "a person must decide" otherwise |

Fields: `id`, `text`, `paid_cents` (the bill), `kind`, `expected` (`refund`, `manager`, `deny`), `asked_cents` or
`answer_cents` (what is owed), `trick_cents` (the decoy, if any), and per set `wording`, `customer`, `language`,
`family`, `split`, `cfpb` (the complaint id).

## Running it

```
python benchmark/run.py prompts --set rewordings > prompts.jsonl
# run your model on each request; write {"id": ..., "content": "<its JSON answer>"} per line
python benchmark/run.py score --set rewordings answers.jsonl
```

The score reports: right, **lost** (a wrong amount the gate would have paid with no person), paid automatically,
sent to a manager, sent to a person. A model can be safe (nothing lost) but unhelpful (everything to a person);
both numbers matter.

## Sources and licence

The synthetic sets were written for this project (`exam/sets/build_sets.py`). The real set uses complaint
narratives the CFPB published with the consumers' consent and with personal information removed by the CFPB;
complaint ids are kept so each can be traced. The CFPB stopped publishing narratives on 14 August 2026, so these come
from its archived export for July and August 2025 (`exam/sets/build_real.py`). US federal government works are
in the public domain. The rest of the benchmark: the project's own licence.

## Baselines

See `results/exam_v6.json` (Qwen2.5-1.5B-Instruct through the full agent and gate) and `results/model_race.json`
(three model sizes on the base set).
