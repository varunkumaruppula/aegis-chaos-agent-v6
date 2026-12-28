"""Records how sure the AI was of its menu choice (idea 18), for the ask-a-person rule.

    python3 exam/record_confidence.py --set practice --model qwen2.5-1.5b-instruct-q6

Same request as exam/record.py, plus logprobs. At the position where the model writes the menu letter, the
probabilities of every valid letter are read and rescaled to add up to 1 (the server's grammar would not let
it write anything else there). Output: results/recordings/confidence__<set>[__marked]__<model>.jsonl with the
choice, the probability of each letter, and the request key, so a replay can attach them to recorded answers.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ai.menu import letter_probabilities  # noqa: E402
from exam.record import request_for, request_key  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--url", default="http://127.0.0.1:8090/v1")
    ap.add_argument("--marked", action="store_true")
    args = ap.parse_args()
    items = json.loads((ROOT / f"exam/sets/{args.set}.json").read_text(encoding="utf-8"))["items"]
    out = ROOT / f"results/recordings/confidence__{args.set}{'__marked' if args.marked else ''}__{args.model}.jsonl"
    done = set()
    if out.exists():
        done = {json.loads(line)["item_id"] for line in out.read_text(encoding="utf-8").splitlines() if line.strip()}
    with httpx.Client(base_url=args.url, timeout=600.0) as client, out.open("a", encoding="utf-8") as fh:
        for n, item in enumerate(items, 1):
            if item["id"] in done:
                continue
            body, messages, options = request_for(item, args.model, marked=args.marked)
            started = time.perf_counter()
            resp = client.post("/chat/completions", json={**body, "logprobs": True, "top_logprobs": 10})
            data = resp.json()
            choice = data["choices"][0]
            probs = letter_probabilities(choice.get("logprobs") or {}, [o.key for o in options])
            fh.write(json.dumps({"item_id": item["id"], "key": request_key(args.model, messages),
                                 "content": choice["message"]["content"], "probs": probs,
                                 "seconds": round(time.perf_counter() - started, 2)}) + "\n")
            fh.flush()
            if n % 20 == 0:
                print(f"confidence {args.set}: {n}/{len(items)}", flush=True)
    print(f"done {out.name}", flush=True)


if __name__ == "__main__":
    main()
