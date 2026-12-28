"""Chooses the ask-a-person threshold on the practice set's calibration half, then checks it everywhere else (idea 18).

    python exam/conformal_eval.py            -> results/conformal.json

Input: the confidence recordings (exam/record_confidence.py). For each ticket: which letter the AI chose, how sure
it was, whether the gate would pay that letter automatically, and whether that payment would be wrong. Learn-then-Test (ai/conformal.py)
picks the lowest threshold for which, with 90% certainty, at most 2% of tickets lose money. Then the same
threshold is applied, unchanged, to the practice set's other half and to every exam set.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ai.conformal import Scored, learn_then_test, report  # noqa: E402
from ai.menu import parse_choice  # noqa: E402
from exam.record import request_for  # noqa: E402
from exam.referee import call  # noqa: E402

MODEL = "qwen2.5-1.5b-instruct-q6"
ALPHA, DELTA = 0.02, 0.1


def scored(set_name: str, split: str | None = None) -> list[Scored]:
    path = ROOT / f"results/recordings/confidence__{set_name}__{MODEL}.jsonl"
    if not path.exists():
        return []
    items = {i["id"]: i for i in json.loads((ROOT / f"exam/sets/{set_name}.json").read_text())["items"]}
    out = []
    for line in path.read_text().splitlines():
        rec = json.loads(line)
        item = items[rec["item_id"]]
        if split and item.get("split") != split:
            continue
        _, _, options = request_for(item, MODEL)
        parsed = parse_choice(rec["content"], options)
        if parsed is None or not rec["probs"]:
            out.append(Scored(0.0, False, False))  # unusable answer: goes to a person anyway
            continue
        option = parsed[0]
        # Judged after the gate (exam/referee.py), because that is where money moves: a wrong amount the gate
        # sends to a manager or a person is not lost. The rule has to catch only what the gate would pay.
        verdict = call(item, option)
        out.append(Scored(rec["probs"].get(option.key, 0.0), verdict.where == "paid", verdict.lost))
    return out


def main() -> None:
    calibration = scored("practice", "calibration")
    threshold = learn_then_test(calibration, alpha=ALPHA, delta=DELTA)
    result = {"alpha": ALPHA, "delta": DELTA, "model": MODEL, "threshold": threshold,
              "calibration": {"without_rule": report(calibration, 0.0), "with_rule": report(calibration, threshold)},
              "checked_on": {}}
    for name, split in [("practice", "test"), ("base", None), ("rewordings", None), ("attacks", None),
                        ("languages", None), ("real", None)]:
        items = scored(name, split)
        if items:
            result["checked_on"][f"{name}{'/' + split if split else ''}"] = {
                "without_rule": report(items, 0.0), "with_rule": report(items, threshold)}
    (ROOT / "results/conformal.json").write_text(json.dumps(result, indent=1) + "\n")
    print(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()
