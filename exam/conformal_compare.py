"""Probabilities or asking five times; a 2% or a 1% target (idea 18, measured as the idea list asked).

    python3 exam/conformal_compare.py      -> results/conformal_compare.json

Input: results/recordings/agreement__{practice,training}__<model>.jsonl (exam/sample_agreement.py). Two scores
for the same answers: the probability of the chosen letter, and the share of five samples that agree with it.
For each score and each target (alpha 2% and 1%, delta 10%), Learn-then-Test (ai/conformal.py) chooses a
threshold on calibration tickets; the result is then checked on the practice set's secret test half.

Calibration first on the practice set's calibration half (200 tickets), as before; then, for the probability
score, with the 360 training tickets added (560; they were recorded with probabilities only, to save an hour). With 200 tickets a 1% target can never be shown: even with no losses at all, the chance of
seeing none when the true rate is 1% is 0.99^200 = 13%, above delta. The training tickets were written with
other templates, so adding them assumes they are like real tickets; the check on the test half shows whether
that holds.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ai.conformal import Scored, learn_then_test, report  # noqa: E402
from ai.menu import parse_choice  # noqa: E402
from exam.record import request_for  # noqa: E402
from exam.referee import call  # noqa: E402

MODEL = "qwen2.5-1.5b-instruct-q6"
GRID = sorted({round(0.30 + 0.01 * i, 2) for i in range(70)} | {0.2, 0.4, 0.6, 0.8, 1.0})


def scored(set_name: str, split: str | None) -> dict[str, list[Scored]]:
    items = {i["id"]: i for i in json.loads((ROOT / f"exam/sets/{set_name}.json").read_text())["items"]}
    path = ROOT / f"results/recordings/agreement__{set_name}__{MODEL}.jsonl"
    out: dict[str, list[Scored]] = {"probability": [], "agreement": []}
    for line in path.read_text().splitlines():
        rec = json.loads(line)
        item = items[rec["item_id"]]
        if split and item.get("split") != split:
            continue
        _, _, options = request_for(item, MODEL)
        parsed = parse_choice(rec["greedy"], options)
        if parsed is None:  # an unusable answer goes to a person anyway
            out["probability"].append(Scored(0.0, False, False))
            if rec["samples"]:
                out["agreement"].append(Scored(0.0, False, False))
            continue
        option = parsed[0]
        verdict = call(item, option)
        out["probability"].append(Scored(rec["probs"].get(option.key, 0.0), verdict.where == "paid", verdict.lost))
        if rec["samples"]:
            same = sum(1 for s in rec["samples"] if (p := parse_choice(s, options)) and p[0].key == option.key)
            out["agreement"].append(Scored(same / len(rec["samples"]), verdict.where == "paid", verdict.lost))
    return out


def main() -> None:
    cal = scored("practice", "calibration")
    extra = scored("training", None)
    test = scored("practice", "test")
    result: dict[str, Any] = {"model": MODEL, "delta": 0.1, "tickets": {"calibration": len(cal["probability"]),
                                                        "training_added": len(extra["probability"]),
                                                        "test": len(test["probability"])}, "runs": []}
    for score in ("probability", "agreement"):
        for alpha in (0.02, 0.01):
            calibrations = [("practice calibration half", cal[score])]
            if extra[score]:  # the training tickets were recorded with probabilities only (no five samples)
                calibrations.append(("plus training tickets", cal[score] + extra[score]))
            for label, calib in calibrations:
                t = learn_then_test(calib, alpha=alpha, delta=0.1, grid=GRID)
                result["runs"].append({"score": score, "alpha": alpha, "calibrated_on": label, "threshold": t,
                                       "calibration": report(calib, t), "test_half": report(test[score], t)})
    result["without_any_rule"] = {"test_half": report(test["probability"], 0.0)}
    (ROOT / "results/conformal_compare.json").write_text(json.dumps(result, indent=1) + "\n")
    for r in result["runs"]:
        print(r["score"], r["alpha"], r["calibrated_on"], r["threshold"], r["test_half"])


if __name__ == "__main__":
    main()
