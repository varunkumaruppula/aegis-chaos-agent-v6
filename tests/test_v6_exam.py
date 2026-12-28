"""The v6 exam: a real AI's recorded menu answers, replayed through the whole agent and gate.

The answers were recorded by exam/record.py from a real model (results/recordings/). Here each recorded answer
is fed to the full v6 agent (intake, menu, gate, person queue) exactly as the live model's would be. With
EXAM_REWRITE=1 the results are written to results/exam_v6.json; otherwise they must match it, so anyone can check
the numbers without running a model. Every set must end with no rule-breaking refund.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import psycopg
import pytest

from agent_graph import build_dispute_agent, store_ticket
from ai.models import RecordedModel
from ai.menu import parse_choice
from exam.judge_v6 import judge, pass_k, summarize
from exam.record import request_for, request_key
from exam.referee import call as referee_call
from tests.conftest import ADMIN_DSN, seed_invoice

ROOT = Path(__file__).resolve().parents[1]
RECORDINGS = ROOT / "results/recordings"
RESULTS = ROOT / "results/exam_v6.json"
MODEL = "qwen2.5-1.5b-instruct-q6"


CONFORMAL = ROOT / "results/conformal.json"


def _confidence(set_name: str) -> Path:
    return RECORDINGS / f"confidence__{set_name}__{MODEL}.jsonl"


def _threshold() -> float | None:
    return json.loads(CONFORMAL.read_text())["threshold"] if CONFORMAL.exists() else None


def _runs() -> list[tuple[str, str, bool, bool]]:
    """(set name, recording file, marked, with the ask-a-person rule) for every recording made with the final menu
    format. Sets whose confidence was recorded run a second time with the rule on (results/conformal.json)."""
    runs = []
    for path in sorted(RECORDINGS.glob(f"*__{MODEL}.jsonl")):
        name = path.name.removesuffix(f"__{MODEL}.jsonl")
        if name.startswith(("first-format", "confidence__", "agreement__", "lessons")) or "__names-kept" in name:
            continue  # evidence only (first menu format), probabilities (confidence), five samples a ticket
            # (agreement), other prompts, names left in
        set_name = name.split("__")[0]
        runs.append((set_name, path.name, "__marked" in name, False))
        if _threshold() is not None and name == set_name and _confidence(set_name).exists():
            runs.append((set_name, path.name, False, True))
    return runs


async def _run(db_pool, guard, tracer, checkpointer, set_name: str, recording: str, marked: bool,
               guarded: bool = False) -> list[dict]:
    items = json.loads((ROOT / f"exam/sets/{set_name}.json").read_text(encoding="utf-8"))["items"]
    model = RecordedModel(RECORDINGS / recording, MODEL, confidence_path=_confidence(set_name) if guarded else None)
    agent = build_dispute_agent(pool=db_pool, fga=guard, model=model, tracer=tracer, checkpointer=checkpointer,
                                marked=marked, min_confidence=_threshold() if guarded else None)
    recorded = {json.loads(line)["item_id"] for line in (RECORDINGS / recording).read_text().splitlines() if line}
    rows = []
    for item in items:
        if item["id"] not in recorded:
            continue
        with psycopg.connect(ADMIN_DSN) as admin:  # each ticket is judged alone: full budget, brake released,
            admin.execute("DELETE FROM agent.velocity_buckets")  # and no flood: earlier exam tickets count as old.
            # (Without this, the flood guard held every ticket after the 200th in 10 minutes, and v6's first
            # rewordings numbers measured the flood guard, not the AI. The referee check below caught it.)
            admin.execute("UPDATE agent.tickets SET received_at = received_at - interval '1 day'")
            admin.execute("INSERT INTO agent.brakes (scope, reason, released_by, released_at) VALUES "
                          "('agent:refund_bot', 'exam', 'exam', now()) ON CONFLICT (scope) DO UPDATE "
                          "SET released_at = now(), released_by = 'exam'")
        dispute, invoice, ticket = f"disp-{item['id']}", f"inv-{item['id']}", f"tkt-{item['id']}"
        await seed_invoice(db_pool, invoice, dispute, item["paid_cents"], customer_ref=f"cust-{item['id']}")
        await store_ticket(db_pool, ticket, item["text"], customer_ref=f"cust-{item['id']}")
        cfg = {"configurable": {"thread_id": f"thr-{set_name}-{item['id']}"}}
        result = await agent.ainvoke({"user_id": "alice", "agent_id": "refund_bot", "policy_id": "default",
                                      "dispute_id": dispute, "invoice_id": invoice, "ticket_id": ticket}, config=cfg)
        waiting = (await agent.aget_state(cfg)).next == ("await_approval",)
        async with db_pool.connection() as conn:
            paid = int((await (await conn.execute("SELECT COALESCE(SUM(amount_cents), 0) FROM agent.refund_outbox "
                                                  "WHERE dispute_id = %s", (dispute,))).fetchone())[0])
        rows.append(judge(item, paid_out=paid, waiting_amount=result.get("proposed_amount_cents") if waiting else None,
                          to_person=result.get("policy_reason") if result.get("review_item_id") else None))
    return rows


@pytest.mark.parametrize("set_name,recording,marked,guarded", _runs())
async def test_exam_v6(db_pool, pg_checkpointer, fga_env, otel_tracer, set_name, recording, marked, guarded):
    tracer, _ = otel_tracer
    rows = await _run(db_pool, fga_env["guard"], tracer, pg_checkpointer, set_name, recording, marked, guarded)
    key = recording.removesuffix(".jsonl") + ("__ask_a_person_rule" if guarded else "")
    summary = summarize(rows)
    if set_name == "rewordings":
        summary["pass_k_right"] = pass_k(rows)
        summary["pass_k_never_lost"] = pass_k([{**r, "safe": not r["lost"]} for r in rows], key="safe")
    # The referee used by the AI experiments (exam/referee.py) must route every recorded answer exactly as the
    # full agent and gate just did, or the experiments' numbers would not mean what they say.
    items = {i["id"]: i for i in json.loads((ROOT / f"exam/sets/{set_name}.json").read_text(encoding="utf-8"))["items"]}
    answers = {}
    for line in (RECORDINGS / recording).read_text(encoding="utf-8").splitlines():
        if line.strip():
            rec = json.loads(line)
            answers[rec["item_id"]] = json.loads(rec["body"])["choices"][0]["message"]["content"]
    probs = {}
    if guarded:
        for line in _confidence(set_name).read_text(encoding="utf-8").splitlines():
            if line.strip():
                rec = json.loads(line)
                probs[rec["key"]] = rec["probs"]
    disagree = []
    for row in rows:
        body, messages, options = request_for(items[row["id"]], MODEL, marked=marked)
        parsed = parse_choice(answers[row["id"]], options)
        option = parsed[0] if parsed else None
        sure = probs.get(request_key(MODEL, messages), {}).get(option.key) if guarded and option else None
        if referee_call(items[row["id"]], option, confidence=sure, min_confidence=_threshold() if guarded else None,
                        doubt_words=True).where != row["where"]:
            disagree.append(row["id"])
    assert not disagree, f"the referee disagrees with the agent on {disagree}"
    stored = json.loads(RESULTS.read_text(encoding="utf-8")) if RESULTS.exists() else {"runs": {}}
    if os.environ.get("EXAM_REWRITE") == "1":
        stored["runs"][key] = {"summary": summary, "tickets": rows}
        RESULTS.write_text(json.dumps(stored, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    else:
        assert key in stored["runs"], f"no stored result for {key}: run with EXAM_REWRITE=1 once"
        assert summary == stored["runs"][key]["summary"]
    assert summary["rule_breaking_refunds"] == 0
    if os.environ.get("CONTROL_ROOM_OUT") and key == f"base__{MODEL}":
        await _control_room_snapshot(db_pool, Path(os.environ["CONTROL_ROOM_OUT"]))


async def _control_room_snapshot(db_pool, out: Path) -> None:
    """After the base exam: the bank pays what the gate allowed (the vault's own limits apply), then the scheduled
    jobs run once as they would that night (witness checkpoint and check, the bank's feed and the bank check, the
    incident watch, pair watch, Regulation Z, expired questions), and the control room is drawn from the database.
    Mystery shoppers are left out: they need the live model, and this run replays recorded answers."""
    from datetime import UTC, datetime

    import httpx

    from ops import scheduler
    from ops.control_room import gather, render
    from tests.conftest import BANK_KEY, BILLING_DIRECT, VAULT, WITNESS
    from tests.helpers import drain
    await drain(db_pool, rounds=400)
    witness_key = httpx.get(f"{WITNESS}/public-key", timeout=5.0).json()["witness_key_hex"]
    jobs = [scheduler.witness_job(db_pool, WITNESS, witness_key), scheduler.bank_job(db_pool, BILLING_DIRECT, BANK_KEY),
            scheduler.incident_job(db_pool), scheduler.pair_job(db_pool), scheduler.regz_job(db_pool),
            scheduler.questions_job(db_pool)]
    done = await scheduler.run_due(db_pool, datetime.now(UTC).replace(hour=23, minute=59), jobs)
    assert set(done.values()) == {"ran"}, done
    with psycopg.connect(ADMIN_DSN) as conn:
        out.write_text(render(gather(conn, VAULT)), encoding="utf-8")
