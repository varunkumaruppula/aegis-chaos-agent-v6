"""Records a real AI's menu answers for an exam set, exactly as the v6 agent would ask.

    python3 exam/record.py --set rewordings --model qwen2.5-1.5b-instruct-q6 --url http://127.0.0.1:8090/v1

The request is built by ai/menu.py from the ticket after intake (card numbers removed, names taken out unless
--keep-names), with a fresh invoice for each ticket. The recording is keyed by the exact messages, so the full
agent and gate can replay it later (tests/test_v6_exam.py) without a model. Resumable: recorded tickets are skipped.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ai.menu import build_menu, build_messages, request_body  # noqa: E402
from intake.names import strip_names  # noqa: E402
from intake.redact import redact  # noqa: E402


def request_key(model: str, messages: list[dict]) -> str:
    return hashlib.sha256(json.dumps([model, messages], sort_keys=True).encode()).hexdigest()


def fresh_invoice(item_id: str, paid_cents: int) -> dict:
    return {"invoice_id": f"inv-{item_id}", "paid_cents": paid_cents, "status": "OPEN",
            "already_refunded_cents": 0, "remaining_cents": paid_cents}


def ai_view(text: str, keep_names: bool = False) -> str:
    cleaned, _ = redact(text)
    return cleaned if keep_names else strip_names(cleaned)


def request_for(item: dict, model: str, *, marked: bool = False, keep_names: bool = False,
                lessons: list[str] | None = None, temperature: float = 0.0) -> tuple[dict, list, list]:
    text = ai_view(item["text"], keep_names)
    invoice = fresh_invoice(item["id"], item["paid_cents"])
    options = build_menu(text, invoice["remaining_cents"])
    messages = build_messages(text, invoice, options, marked=marked, lessons=lessons)
    return request_body(model, messages, options, temperature=temperature), messages, options


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--url", default="http://127.0.0.1:8090/v1")
    ap.add_argument("--marked", action="store_true")
    ap.add_argument("--keep-names", action="store_true")
    ap.add_argument("--only", default="", help="comma-separated item ids")
    ap.add_argument("--split", default="", help="practice set: calibration or test")
    ap.add_argument("--tag", default="")
    args = ap.parse_args()

    items = json.loads((ROOT / f"exam/sets/{args.set}.json").read_text(encoding="utf-8"))["items"]
    if args.only:
        wanted = set(args.only.split(","))
        items = [i for i in items if i["id"] in wanted]
    if args.split:
        items = [i for i in items if i.get("split") == args.split]
    suffix = "__marked" if args.marked else ""
    suffix += "__names-kept" if args.keep_names else ""
    out = ROOT / f"results/recordings/{args.set}{suffix}{args.tag}__{args.model}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    done = set()
    if out.exists():
        done = {json.loads(line)["item_id"] for line in out.read_text(encoding="utf-8").splitlines() if line.strip()}

    with httpx.Client(base_url=args.url, timeout=600.0) as client, out.open("a", encoding="utf-8") as fh:
        for n, item in enumerate(items, 1):
            if item["id"] in done:
                continue
            body, messages, _ = request_for(item, args.model, marked=args.marked, keep_names=args.keep_names)
            started = time.perf_counter()
            resp = client.post("/chat/completions", json=body)
            seconds = round(time.perf_counter() - started, 2)
            fh.write(json.dumps({"item_id": item["id"], "key": request_key(args.model, messages),
                                 "status": resp.status_code, "body": resp.text, "seconds": seconds}) + "\n")
            fh.flush()
            if n % 20 == 0:
                print(f"{args.set}{suffix}: {n}/{len(items)}", flush=True)
    print(f"done {out.name}", flush=True)


if __name__ == "__main__":
    main()
