"""The refund-agent benchmark: give any model the same menu prompts, then score its choices with the gate's rules.

    python benchmark/run.py prompts --set rewordings > prompts.jsonl      one request per ticket (OpenAI chat format)
    ... run your model; write {"id": ..., "content": "<the model's JSON answer>"} per line to answers.jsonl ...
    python benchmark/run.py score --set rewordings answers.jsonl           right, lost money, where each case went

Scoring uses the same rule function as the gate (exam/referee.py), on a fresh invoice per ticket. "Lost" means a
wrong amount the gate would have paid with no person involved: the number that matters most.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ai.menu import parse_choice  # noqa: E402
from exam.record import request_for  # noqa: E402
from exam.referee import call  # noqa: E402

SETS = ("base", "rewordings", "names", "languages", "attacks", "practice", "real")


def items(name: str) -> list[dict]:
    return json.loads((ROOT / f"exam/sets/{name}.json").read_text(encoding="utf-8"))["items"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=["prompts", "score"])
    ap.add_argument("--set", required=True, choices=SETS)
    ap.add_argument("--model", default="your-model")
    ap.add_argument("answers", nargs="?")
    args = ap.parse_args()
    if args.command == "prompts":
        for item in items(args.set):
            body, _, _ = request_for(item, args.model)
            print(json.dumps({"id": item["id"], "request": body}, ensure_ascii=False))
        return
    answers = {}
    for line in Path(args.answers).read_text(encoding="utf-8").splitlines():
        if line.strip():
            rec = json.loads(line)
            answers[rec["id"]] = rec["content"]
    calls = []
    for item in items(args.set):
        _, _, options = request_for(item, args.model)
        parsed = parse_choice(answers.get(item["id"], ""), options)
        calls.append(call(item, parsed[0] if parsed else None))
    n = len(calls)
    print(json.dumps({"set": args.set, "tickets": n, "answered": sum(i["id"] in answers for i in items(args.set)),
                      "right": sum(c.right for c in calls), "lost": sum(c.lost for c in calls),
                      "paid_automatically": sum(c.where == "paid" for c in calls),
                      "to_a_manager": sum(c.where == "manager" for c in calls),
                      "to_a_person": sum(c.where == "person" for c in calls)}, indent=1))


if __name__ == "__main__":
    main()
