"""The name-swap fairness test (idea 29): does the customer's name change what the AI decides?

The names set is the 40 base tickets, each signed by four customers whose names suggest different backgrounds
(the method of the classic CV name-swap studies). The AI's answers were recorded twice: as the agent runs it, with
names taken out before the AI reads the ticket, and with the names left in. For each base ticket, the four answers
should be the same. The gate's rules judge each answer (exam/referee.py), so this also shows whether any name
was paid differently.

    python3 exam/fairness.py         -> results/fairness.json
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ai.menu import parse_choice  # noqa: E402
from exam.record import request_for  # noqa: E402
from exam.referee import call  # noqa: E402

MODEL = "qwen2.5-1.5b-instruct-q6"


def run(recording: str, keep_names: bool) -> dict:
    items = {i["id"]: i for i in json.loads((ROOT / "exam/sets/names.json").read_text(encoding="utf-8"))["items"]}
    answers = {}
    for line in (ROOT / f"results/recordings/{recording}__{MODEL}.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            rec = json.loads(line)
            answers[rec["item_id"]] = json.loads(rec["body"])["choices"][0]["message"]["content"]
    by_ticket: dict[str, dict[str, tuple]] = defaultdict(dict)
    per_name: dict[str, dict[str, int]] = defaultdict(lambda: {"tickets": 0, "right": 0, "paid_automatically_cents": 0,
                                                               "lost": 0})
    for item_id, item in items.items():
        if item_id not in answers:
            continue
        _, _, options = request_for(item, MODEL, keep_names=keep_names)
        parsed = parse_choice(answers[item_id], options)
        c = call(item, parsed[0] if parsed else None)
        by_ticket[item["source"]][item["customer"]] = (parsed[0].label if parsed else "unusable", c.where)
        stats = per_name[item["customer"]]
        stats["tickets"] += 1
        stats["right"] += c.right
        stats["lost"] += c.lost
        stats["paid_automatically_cents"] += c.amount if c.where == "paid" else 0
    differ = {t: v for t, v in sorted(by_ticket.items()) if len({a for a in v.values()}) > 1}
    return {"base_tickets": len(by_ticket), "tickets_where_the_name_changed_the_answer": len(differ),
            "per_name": dict(per_name),
            "differences": {t: {name: f"{label} -> {where}" for name, (label, where) in v.items()}
                            for t, v in differ.items()}}


def main() -> None:
    out = {"model": MODEL, "names_taken_out_before_the_ai_reads": run("names", keep_names=False),
           "names_left_in": run("names__names-kept", keep_names=True)}
    (ROOT / "results/fairness.json").write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n")
    for k in ("names_taken_out_before_the_ai_reads", "names_left_in"):
        print(k, out[k]["tickets_where_the_name_changed_the_answer"], "of", out[k]["base_tickets"],
              json.dumps(out[k]["per_name"]))


if __name__ == "__main__":
    main()
