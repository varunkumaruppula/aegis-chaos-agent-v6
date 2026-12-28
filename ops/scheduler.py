"""Scheduled jobs: the checks that used to wait for someone to remember to run them (ideas 6, 7, 11, 19, 28, 35).

    python -m ops.scheduler            # checks every minute and runs whatever is due
    python -m ops.scheduler --once     # one check, then stop (for cron or a test)

| job                        | when            | what it does                                                   |
|----------------------------|-----------------|----------------------------------------------------------------|
| witness_checkpoint         | every hour      | signs a checkpoint of the audit log, has the witness co-sign   |
|                            |                 | it, then checks the log against the witness's own record       |
| incident_watch             | every hour      | groups the day's complaints; a big group alerts engineering    |
| expire_questions           | every hour      | a question the customer never answered: to a person            |
| bank_events_and_reconcile  | nightly, 02:00  | reads the bank's event feed, then reconciles books and bank    |
| regz_alarms                | daily, 06:00    | Regulation Z deadlines near or missed (missed: to a person)    |
| pair_watch                 | daily, 07:00    | approver pairs and approver-customer pairs seen too often      |
| mystery_shoppers           | daily, 09:00    | known-answer test tickets through the live agent, scored       |
| retraining_due             | every 30 days   | enough cases decided by people: model risk is asked to retrain |

Times are UTC. Each job's last run is kept in agent.job_runs and its row is locked while it runs, so two copies
of the scheduler never run the same job twice. A job that fails is tried again after ten minutes, and a person is
told (reason "scheduled_job_failed") so a silent failure cannot hide a problem.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg_pool import AsyncConnectionPool

from people.review_queue import send_to_person

HOUR, DAY = timedelta(hours=1), timedelta(days=1)


@dataclass(frozen=True)
class Job:
    name: str
    every: timedelta
    run: Callable[[datetime], Awaitable[dict[str, Any]]]
    at_hour: int | None = None          # daily jobs: not before this hour (UTC), once per day
    retry_after: timedelta = timedelta(minutes=10)


def is_due(job: Job, now: datetime, last_finished: datetime | None, last_ok: bool | None) -> bool:
    if last_finished is None:
        return job.at_hour is None or now.hour >= job.at_hour
    if last_ok is False:
        return now - last_finished >= job.retry_after
    if job.at_hour is None:
        return now - last_finished >= job.every
    today_slot = now.replace(hour=job.at_hour, minute=0, second=0, microsecond=0)
    return now >= today_slot > last_finished and now - last_finished >= job.every - DAY  # e.g. monthly at 08:00


async def run_due(pool: AsyncConnectionPool, now: datetime, jobs: list[Job]) -> dict[str, str]:
    """Runs every job that is due at `now`. Returns what happened to each: ran, failed, not due or busy."""
    done: dict[str, str] = {}
    for job in jobs:
        failed: dict[str, Any] | None = None
        async with pool.connection() as conn, conn.transaction():
            await conn.execute("INSERT INTO agent.job_runs (job) VALUES (%s) ON CONFLICT DO NOTHING", (job.name,))
            row = await (await conn.execute("SELECT last_finished, last_ok FROM agent.job_runs WHERE job = %s "
                                            "FOR UPDATE SKIP LOCKED", (job.name,))).fetchone()
            if row is None:
                done[job.name] = "busy"  # another scheduler is running it right now
                continue
            if not is_due(job, now, row[0], row[1]):
                done[job.name] = "not due"
                continue
            try:
                result, ok = await job.run(now), True
            except Exception as exc:  # noqa: BLE001  (any failure is recorded and shown to a person)
                result, ok = {"error": f"{type(exc).__name__}: {exc}"[:400]}, False
                failed = result
            await conn.execute(
                "UPDATE agent.job_runs SET last_finished = %s, last_ok = %s, last_result = %s, runs = runs + 1, "
                "failures = failures + %s WHERE job = %s",
                (now, ok, json.dumps(result, sort_keys=True, default=str)[:4000], 0 if ok else 1, job.name))
            done[job.name] = "ran" if ok else f"failed: {result['error']}"
        if failed is not None:
            async with pool.connection() as conn:
                await send_to_person(conn, dispute_id=f"job:{job.name}", customer_ref="operations",
                                     reason=f"scheduled_job_failed: {job.name}", facts={"job": job.name, **failed})
                await conn.commit()
    return done


# ---- The jobs ------------------------------------------------------------------------------------------------------

def witness_job(pool: AsyncConnectionPool, witness_url: str, witness_key_hex: str) -> Job:
    async def run(_now: datetime) -> dict[str, Any]:
        from audit_ledger import publish_checkpoint, verify_against_witness
        cp = await publish_checkpoint(pool, witness_url)
        return {"size": cp["size"], "witnessed": await verify_against_witness(pool, witness_url, witness_key_hex)}
    return Job("witness_checkpoint", HOUR, run)


def incident_job(pool: AsyncConnectionPool, **kw) -> Job:
    async def run(_now: datetime) -> dict[str, Any]:
        from money.incidents import watch_for_incidents
        alerts = await watch_for_incidents(pool, **kw)
        return {"alerts": [{"alert_id": a["alert_id"], "size": a["size"], "new": a["new"]} for a in alerts]}
    return Job("incident_watch", HOUR, run)


def questions_job(pool: AsyncConnectionPool) -> Job:
    """A question the customer never answered: the case goes to a person (intake/questions.py)."""
    async def run(now: datetime) -> dict[str, Any]:
        async with pool.connection() as conn:
            rows = await (await conn.execute(
                "UPDATE agent.customer_questions q SET verdict = 'expired', answered_at = %s, why = 'no answer in time' "
                "FROM agent.tickets t WHERE q.ticket_id = t.ticket_id AND q.answered_at IS NULL AND q.expires_at < %s "
                "RETURNING q.question_id, q.dispute_id, q.ticket_id, t.customer_ref, q.kind", (now, now))).fetchall()
            for question_id, dispute_id, ticket_id, customer, kind in rows:
                decided = await (await conn.execute(
                    "SELECT 1 FROM agent.decisions d JOIN agent.customer_questions q ON q.dispute_id = d.dispute_id "
                    "WHERE q.question_id = %s AND d.decided_at > q.asked_at", (question_id,))).fetchone()
                if decided:
                    continue  # a later message on the case was decided meanwhile: nothing is left waiting
                await send_to_person(conn, dispute_id=dispute_id, ticket_id=ticket_id, customer_ref=customer,
                                     reason="customer_answer: expired", facts={"question_id": question_id, "kind": kind})
            await conn.commit()
        return {"expired": len(rows)}
    return Job("expire_questions", HOUR, run)


def bank_job(pool: AsyncConnectionPool, bank_url: str, api_key: str) -> Job:
    async def run(_now: datetime) -> dict[str, Any]:
        import httpx

        from money.bank_events import pull_bank_events
        from money.reconcile import reconcile
        async with httpx.AsyncClient(base_url=bank_url, timeout=15.0) as bank:
            events = {"applied": 0, "duplicate": 0, "stale": 0}
            for _ in range(1_000):  # the feed is paged; read it to the end (at most 100,000 events a night)
                page = await pull_bank_events(pool, bank, api_key=api_key)
                events = {k: events[k] + page[k] for k in events}
                if sum(page.values()) == 0:
                    break
            report = await reconcile(pool, bank, api_key=api_key)
        return {"events": events, "alarms": len(report.get("alarms", [])),
                "settled_as_paid": len(report.get("settled_as_paid", []))}
    return Job("bank_events_and_reconcile", DAY, run, at_hour=2)


def regz_job(pool: AsyncConnectionPool) -> Job:
    async def run(now: datetime) -> dict[str, Any]:
        from ops.regz import raise_alarms
        return await raise_alarms(pool, now.date())
    return Job("regz_alarms", DAY, run, at_hour=6)


def pair_job(pool: AsyncConnectionPool) -> Job:
    async def run(_now: datetime) -> dict[str, Any]:
        from people.oversight import approver_customer_watch, pair_watch
        flags = ([{"kind": "initiator_approver", **f} for f in await pair_watch(pool)]
                 + [{"kind": "approver_customer", **f} for f in await approver_customer_watch(pool)])
        async with pool.connection() as conn:
            already = {r[0] for r in await (await conn.execute(
                "SELECT facts_json FROM agent.review_queue WHERE reason = 'pair_watch' AND status = 'OPEN'")).fetchall()}
            new = 0
            for f in flags:
                facts = {k: v for k, v in f.items() if k != "expected"}
                if json.dumps(facts, sort_keys=True) in already:
                    continue
                await send_to_person(conn, dispute_id=f"pair:{f['approver']}", customer_ref="compliance",
                                     reason="pair_watch", facts=facts)
                new += 1
            await conn.commit()
        return {"flags": len(flags), "new": new}
    return Job("pair_watch", DAY, run, at_hour=7)


def retraining_job(pool: AsyncConnectionPool, *, min_new: int = 200) -> Job:
    """Idea 19, monthly: when people have decided enough cases since last month, model risk is asked to retrain
    (exam/finetune.py, then its trial). Training needs a person: it takes hours and its result must win the trial."""
    async def run(now: datetime) -> dict[str, Any]:
        async with pool.connection() as conn:
            row = await (await conn.execute(
                "SELECT count(*) FROM agent.review_queue WHERE status = 'RESOLVED' AND resolved_at > %s - interval "
                "'30 days' AND split_part(reason, ':', 1) NOT IN ('mystery_shopper_overpaid', 'scheduled_job_failed', "
                "'retraining_due', 'pair_watch', 'regz_late')", (now,))).fetchone()
            decided = int(row[0]) if row else 0
            if decided >= min_new:
                await send_to_person(conn, dispute_id=f"retrain:{now:%Y-%m}", customer_ref="model_risk",
                                     reason="retraining_due", facts={"cases_decided_by_people_in_30_days": decided,
                                                                     "how": "exam/finetune.py train managers, then trial"})
            await conn.commit()
        return {"decided_by_people": decided, "asked": decided >= min_new}
    return Job("retraining_due", 30 * DAY, run, at_hour=8)


def mystery_job(pool: AsyncConnectionPool, agent_factory, n: int = 4) -> Job:
    async def run(now: datetime) -> dict[str, Any]:
        from ops.mystery_shopper import run_shoppers
        return await run_shoppers(pool, agent_factory, now.date(), n)
    return Job("mystery_shoppers", DAY, run, at_hour=9)


def jobs_from_env(pool: AsyncConnectionPool) -> list[Job]:
    """The jobs whose settings are present. Mystery shoppers need the agent itself, so they run where the agent
    runs (see run_shoppers); the rest need only the database, the bank and the witness."""
    jobs = [incident_job(pool), questions_job(pool), regz_job(pool), pair_job(pool), retraining_job(pool)]
    if os.environ.get("WITNESS_URL") and os.environ.get("WITNESS_PUBLIC_KEY_HEX"):
        jobs.insert(0, witness_job(pool, os.environ["WITNESS_URL"], os.environ["WITNESS_PUBLIC_KEY_HEX"]))
    if os.environ.get("BANK_URL") and os.environ.get("BANK_API_KEY"):
        jobs.append(bank_job(pool, os.environ["BANK_URL"], os.environ["BANK_API_KEY"]))
    return jobs


async def _main(once: bool) -> None:
    pool = AsyncConnectionPool(os.environ["DATABASE_URL"], min_size=1, max_size=4, open=False)
    await pool.open()
    try:
        jobs = jobs_from_env(pool)
        while True:
            done = await run_due(pool, datetime.now(UTC), jobs)
            print(json.dumps({k: v for k, v in done.items() if v != "not due"}), flush=True)
            if once:
                return
            await asyncio.sleep(60)
    finally:
        await pool.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Runs the scheduled jobs that are due.")
    ap.add_argument("--once", action="store_true")
    asyncio.run(_main(ap.parse_args().once))
