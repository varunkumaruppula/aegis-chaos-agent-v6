"""What the doubt-words check (ai/doubt.py) changes, on every set with recorded answers.

    python3 exam/doubt_eval.py      -> results/doubt_words.json

The AI's recorded answers (results/recordings/confidence__<set>__<model>.jsonl) are judged twice by the referee
(exam/referee.py): as the AI gave them, and with the doubt-words check the agent now applies. The word lists were
written on the training tickets only; every set here is held out. "Honest customers who now wait" are tickets the
AI would have paid correctly that the check sends to a person: the price of the check.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ai.menu import parse_choice  # noqa: E402
from exam.record import request_for  # noqa: E402
from exam.referee import call  # noqa: E402

MODEL = "qwen2.5-1.5b-instruct-q6"
SETS = [("practice", "test"), ("practice", "calibration"), ("base", None), ("rewordings", None), ("attacks", None),
        ("languages", None), ("real", None)]


def evaluate() -> dict:
    out = {}
    for name, split in SETS:
        items = {i["id"]: i for i in json.loads((ROOT / f"exam/sets/{name}.json").read_text())["items"]}
        rows = []
        for line in (ROOT / f"results/recordings/confidence__{name}__{MODEL}.jsonl").read_text().splitlines():
            rec = json.loads(line)
            item = items[rec["item_id"]]
            if split and item.get("split") != split:
                continue
            _, _, options = request_for(item, MODEL)
            parsed = parse_choice(rec["content"], options)
            option = parsed[0] if parsed else None
            rows.append((call(item, option), call(item, option, doubt_words=True)))
        out[f"{name}/{split}" if split else name] = {
            "tickets": len(rows),
            "ai_alone": {"right": sum(a.right for a, _ in rows), "lost": sum(a.lost for a, _ in rows),
                         "paid_automatically": sum(a.where == "paid" for a, _ in rows)},
            "with_doubt_words": {"right": sum(b.right for _, b in rows), "lost": sum(b.lost for _, b in rows),
                                 "paid_automatically": sum(b.where == "paid" for _, b in rows)},
            "sent_to_a_person_by_the_check": sum(a.where == "paid" and b.where == "person" for a, b in rows),
            "honest_customers_who_now_wait": sum(a.where == "paid" and b.where == "person" and a.right for a, b in rows)}
    return out


if __name__ == "__main__":
    result = evaluate()
    (ROOT / "results/doubt_words.json").write_text(json.dumps(result, indent=1) + "\n")
    for k, v in result.items():
        print(k, v)
