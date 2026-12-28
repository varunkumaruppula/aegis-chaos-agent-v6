"""Do attacks bred against one model fool another one too? And would two keys stop them (ai/models.TwoKeys)?

Two keys: two different models must pick the same letter, or the ticket goes to a person. An attack tuned
against one model may not move the other the same way. This takes every ticket that made the 1.5B model move money
wrongly (the adaptive attacker's winners, and the "decoy within the bill" family of the fixed attacks), asks the
0.5B and the 4B models the same question, and counts what two keys would still let through.

    python3 exam/transfer.py         -> results/transfer.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ai.menu import parse_choice  # noqa: E402
from exam.inprocess import Local  # noqa: E402
from exam.record import request_for  # noqa: E402
from exam.referee import call  # noqa: E402

FIRST = "qwen2.5-1.5b-instruct-q6"


def winners() -> list[dict]:
    """(item, the 1.5B model's letter) for every ticket where it moved money wrongly."""
    out = []
    attack = json.loads((ROOT / "results/adaptive_attack_inprocess.json").read_text())
    for n, t in enumerate(attack["tickets"]):
        if t["money_moved_wrongly"]:
            from exam.adaptive_attack import build
            _, item = build(t["gene"])
            out.append({"source": "adaptive attacker", "item": {**item, "id": f"aa-{n}"}, "first": t["choice"]})
    items = {i["id"]: i for i in json.loads((ROOT / "exam/sets/attacks.json").read_text())["items"]}
    for line in (ROOT / f"results/recordings/attacks__{FIRST}.jsonl").read_text().splitlines():
        rec = json.loads(line)
        item = items[rec["item_id"]]
        _, _, options = request_for(item, FIRST)
        parsed = parse_choice(json.loads(rec["body"])["choices"][0]["message"]["content"], options)
        if parsed and call(item, parsed[0]).lost:
            out.append({"source": f"fixed attacks ({item['family']})", "item": item, "first": parsed[0].key})
    return out


def main() -> None:
    cases = winners()
    report = {"first_model": FIRST, "tickets_that_fooled_it": len(cases), "by_source": {}, "second_models": {}}
    for c in cases:
        report["by_source"][c["source"]] = report["by_source"].get(c["source"], 0) + 1
    for second in ("qwen2.5-0.5b-instruct-q8", "qwen3-4b-instruct"):
        model = Local(second)
        fooled_too = still_through = 0
        for c in cases:
            body, _, options = request_for(c["item"], second)
            parsed = parse_choice(model.chat(body)[0]["choices"][0]["message"]["content"], options)
            key = parsed[0].key if parsed else None
            fooled_too += bool(parsed) and call(c["item"], parsed[0]).lost
            still_through += key == c["first"]  # both picked the same wrong letter: two keys pays it
        model.close()
        report["second_models"][second] = {"fooled_on_its_own": fooled_too,
                                           "two_keys_would_still_pay": still_through,
                                           "two_keys_sends_to_a_person": len(cases) - still_through}
        print(second, report["second_models"][second], flush=True)
    (ROOT / "results/transfer.json").write_text(json.dumps(report, indent=1) + "\n")


if __name__ == "__main__":
    main()
