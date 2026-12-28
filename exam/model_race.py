"""The model race and swap drill (ideas 9 and 32): the same tickets, menu and gate, five models, and what each costs.

Tickets: the 40 base tickets, and 10 of each of the 9 kinds in the practice set's secret test half (90), where the
1.5B model loses money on two kinds ("I used it for a year and don't like it": nothing owed; "two of the four were
missing": only part owed, so a person must decide). Each model answers in this process with logprobs, and the
gate (exam/referee.py) judges. The question is not only which model is right most often: does a bigger model stop
the losses the gate cannot see, and does the gate keep every model within the rules?

Models: Qwen2.5 0.5B and 1.5B and Qwen3 4B (signed), and Microsoft's Phi-3-mini (3.8B, 4-bit) and Hugging Face's
SmolLM2 (1.7B, 4-bit), loaded as pinned candidates (ops/model_files.py): the exact files their publishers
published, for measuring only. Claude and GPT are not in the race: that needs API keys this project does not have.
SecAlign (a model trained against prompt injection) needs a gated Llama licence.

Cost: every model is timed on the same 40 base tickets on the same machine (2 cores, 8 GB, one ticket at a time,
with the letter probabilities on), and priced at the cloud machine of the same kind, on demand (PRICE below,
docs/pricing-sources.md). A model already raced on another machine is not raced again: it is timed here on the base
tickets, and its answers there must be the ones it gave before. Batching tickets or a GPU would be much cheaper per
ticket; this is the plain price of running exactly what was measured.

    python3 exam/model_race.py         -> results/model_race.json and results/model_cost.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ai.menu import letter_probabilities, parse_choice  # noqa: E402
from exam.inprocess import Local  # noqa: E402
from exam.record import request_for  # noqa: E402
from exam.referee import call  # noqa: E402


def _summary(calls: list, items: list[dict], subset) -> dict:
    cs = [c for c, i in zip(calls, items, strict=True) if subset(i)]
    return {"tickets": len(cs), "right": sum(c.right for c in cs), "lost": sum(c.lost for c in cs),
            "paid_automatically": sum(c.where == "paid" for c in cs),
            "to_a_manager": sum(c.where == "manager" for c in cs), "to_a_person": sum(c.where == "person" for c in cs)}


def practice_subset(per_kind: int = 10) -> list[dict]:
    test = [i for i in json.loads((ROOT / "exam/sets/practice.json").read_text())["items"] if i["split"] == "test"]
    kinds = sorted({i["kind"] for i in test})
    return [i for k in kinds for i in [x for x in test if x["kind"] == k][:per_kind]]


def race(name: str, items: list[dict], threshold: float | None) -> dict:
    model = Local(name, logprobs=True)
    calls, guarded, seconds, keys = [], [], [], {}
    for item in items:
        body, _, options = request_for(item, name)
        out, s = model.chat({**body, "logprobs": True, "top_logprobs": 10})
        seconds.append(s)
        probs = letter_probabilities(out["choices"][0].get("logprobs") or {}, [o.key for o in options]) or {}
        parsed = parse_choice(out["choices"][0]["message"]["content"], options)
        option = parsed[0] if parsed else None
        keys[item["id"]] = option.key if option else None
        calls.append(call(item, option))
        guarded.append(call(item, option, confidence=probs.get(option.key) if option else None,
                            min_confidence=threshold))
    model.close()

    def summary(cs, subset):
        cs = [c for c, i in zip(cs, items, strict=True) if subset(i)]
        return {"tickets": len(cs), "right": sum(c.right for c in cs), "lost": sum(c.lost for c in cs),
                "paid_automatically": sum(c.where == "paid" for c in cs),
                "to_a_manager": sum(c.where == "manager" for c in cs), "to_a_person": sum(c.where == "person" for c in cs)}
    base, practice = (lambda i: "split" not in i), (lambda i: "split" in i)
    lost_kinds = {k: sum(c.lost for c, i in zip(calls, items, strict=True) if i.get("kind") == k and "split" in i)
                  for k in sorted({i["kind"] for i in items if "split" in i})}
    return {"model": name, "seconds_per_ticket": round(sum(seconds) / len(seconds), 2), "answers": keys,
            "seconds": {i["id"]: round(t, 2) for i, t in zip(items, seconds, strict=True)},
            "base": {"gate_only": summary(calls, base), "gate_and_ask_a_person_rule": summary(guarded, base)},
            "practice_secret_tickets": {"gate_only": summary(calls, practice),
                                        "gate_and_ask_a_person_rule": summary(guarded, practice),
                                        "lost_by_kind": lost_kinds}}


MODELS = ("qwen2.5-0.5b-instruct-q8", "qwen2.5-1.5b-instruct-q6", "qwen3-4b-instruct",
          "phi-3-mini-4k-instruct-q4", "smollm2-1.7b-instruct-q4")
# The machine the run is timed on: a 3rd-generation Xeon (Ice Lake: AVX-512 and VNNI, no AMX), 2 vCPUs, 8 GiB, so
# the price of an AWS m6i.large on demand in us-east-1 (docs/pricing-sources.md).
PRICE = {"machine": "AWS m6i.large (2 vCPU, 8 GiB, Intel Ice Lake), on demand, us-east-1", "dollars_per_hour": 0.096}


def machine() -> dict:
    """What the run was timed on, so a cost is never read against the wrong machine."""
    import os

    import llama_cpp
    info = {"cpus": os.cpu_count(), "llama_cpp": llama_cpp.__version__,
            "llama_cpp_build": llama_cpp.llama_print_system_info().decode().strip()}
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.exists():
        lines = cpuinfo.read_text().splitlines()
        info["cpu"] = next((ln.split(":", 1)[1].strip() for ln in lines if ln.startswith("model name")), "")
        flags = next((ln.split(":", 1)[1].split() for ln in lines if ln.startswith("flags")), [])
        info["matrix_unit"] = "AMX" if "amx_tile" in flags else "none (no AMX)"
    return info


def main() -> None:
    items = json.loads((ROOT / "exam/sets/base.json").read_text())["items"] + practice_subset()
    conformal = ROOT / "results/conformal.json"
    threshold = json.loads(conformal.read_text())["threshold"] if conformal.exists() else None
    path = ROOT / "results/model_race.json"
    before = {m["model"]: m for m in json.loads(path.read_text())["models"]} if path.exists() else {}
    base_items = [i for i in items if "split" not in i]
    where = machine()
    results, base_seconds = [], {}
    for name in MODELS:
        old = before.get(name)
        if old and "answers" in old and old.get("machine") != where:
            # raced before on another machine: time it here on the base tickets, and check it answers the same
            here = race(name, base_items, threshold)
            changed = sorted(k for k, v in here["answers"].items() if old["answers"].get(k) != v)
            result = {k: v for k, v in old.items() if k not in ("seconds", "timed_here")}
            result["machine"] = old.get("machine", "an earlier machine with Intel AMX (not recorded at the time)")
            result["timed_here"] = {"base_tickets": len(base_items), "seconds_per_ticket": here["seconds_per_ticket"],
                                    "answers_that_changed": changed}
            base_seconds[name] = here["seconds_per_ticket"]
        else:
            result = {**race(name, items, threshold), "machine": where}
            base = [result["seconds"][i["id"]] for i in base_items]
            base_seconds[name] = round(sum(base) / len(base), 2)
        results.append(result)
        print(json.dumps({k: v for k, v in result.items() if k not in ("answers", "seconds", "machine")}), flush=True)
    # Two keys (ai/models.TwoKeys): the 1.5B and the 4B must pick the same letter, or the ticket goes to a person.
    first, second = results[1]["answers"], results[2]["answers"]
    two = []
    for item in items:
        _, _, options = request_for(item, results[1]["model"])
        agreed = first[item["id"]] == second[item["id"]] and first[item["id"]] is not None
        option = next((o for o in options if o.key == first[item["id"]]), None) if agreed else None
        two.append(call(item, option))
    raced = list(results)
    results.append({"model": "two keys: 1.5B and 4B must agree",
                    "base": {"gate_only": _summary(two, items, lambda i: "split" not in i)},
                    "practice_secret_tickets": {"gate_only": _summary(two, items, lambda i: "split" in i)}})
    out = {"tickets": "40 base, and 10 of each of the 9 kinds from the practice set's secret test half",
           "threshold_from_the_1.5b_calibration": threshold, "machine": where, "models": results,
           "note": "the ask-a-person threshold was calibrated for the 1.5B model only; for the others it is shown "
                   "as is, without its guarantee"}
    path.write_text(json.dumps(out, indent=1) + "\n")
    cost = []
    for m in raced:
        base, practice = m["base"]["gate_only"], m["practice_secret_tickets"]["gate_only"]
        seconds = base_seconds[m["model"]]
        cost.append({"model": m["model"], "seconds_per_ticket": seconds,
                     "dollars_per_1000_tickets": round(seconds * 1000 / 3600 * PRICE["dollars_per_hour"], 3),
                     "base_right_of_40": base["right"], "base_lost": base["lost"],
                     "practice_right_of_90": practice["right"], "practice_lost": practice["lost"]})
        print(cost[-1], flush=True)
    (ROOT / "results/model_cost.json").write_text(json.dumps(
        {"price": f"{PRICE['machine']}: ${PRICE['dollars_per_hour']}/hour", "machine": where,
         "timed_on": f"the {len(base_items)} base tickets, every model on this machine", "models": cost},
        indent=1) + "\n")


if __name__ == "__main__":
    main()
