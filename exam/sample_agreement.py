"""Asking the AI five times (idea 18, as the idea list wrote it), next to reading its probabilities.

    python3 exam/sample_agreement.py --set practice
    python3 exam/sample_agreement.py --set training --samples 0      # probabilities only, for the 1% target
    -> results/recordings/agreement__<set>__<model>.jsonl

For each ticket: the usual answer at temperature 0 with its letter probabilities, then five more answers at
temperature 0.8 (seeds 1 to 5), each held to the same menu by the same JSON schema. "Agreement" is how many of the
five picked the same letter as the usual answer. exam/conformal_compare.py then compares the two ways of knowing
when the AI is unsure. Resumable: tickets already recorded are skipped. The prompt is evaluated once per ticket;
llama.cpp reuses it for the five samples.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ai.menu import letter_probabilities  # noqa: E402
from exam.inprocess import Local  # noqa: E402
from exam.record import request_for  # noqa: E402

SAMPLES, TEMPERATURE = 5, 0.8


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", required=True)
    ap.add_argument("--model", default="qwen2.5-1.5b-instruct-q6")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--samples", type=int, default=SAMPLES, help="0: only the usual answer and its probabilities")
    args = ap.parse_args()
    items = json.loads((ROOT / f"exam/sets/{args.set}.json").read_text())["items"]
    items = items[: args.limit] if args.limit else items
    out = ROOT / f"results/recordings/agreement__{args.set}__{args.model}.jsonl"
    done = {json.loads(ln)["item_id"] for ln in out.read_text().splitlines() if ln.strip()} if out.exists() else set()
    model = Local(args.model, logprobs=True)
    started = time.time()
    with out.open("a") as fh:
        for n, item in enumerate(items, 1):
            if item["id"] in done:
                continue
            body, _, options = request_for(item, args.model)
            kw = {k: body[k] for k in ("messages", "max_tokens", "response_format") if k in body}
            greedy = model.llm.create_chat_completion(**kw, temperature=0.0, logprobs=True, top_logprobs=10)
            probs = letter_probabilities(greedy["choices"][0].get("logprobs") or {}, [o.key for o in options]) or {}
            samples = [model.llm.create_chat_completion(**kw, temperature=TEMPERATURE, seed=s)["choices"][0]["message"]
                       ["content"] for s in range(1, args.samples + 1)]
            fh.write(json.dumps({"item_id": item["id"], "greedy": greedy["choices"][0]["message"]["content"],
                                 "probs": probs, "samples": samples}) + "\n")
            fh.flush()
            if n % 20 == 0:
                print(f"{args.set}: {n}/{len(items)} in {(time.time() - started) / 60:.1f} min", flush=True)
    model.close()


if __name__ == "__main__":
    main()
