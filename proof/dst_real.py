"""Seeded fault injection over the REAL code (idea 15, the half that was missing).

proof/dst.py runs thousands of seeds over a model of the relay protocol. This runs the real code instead: the
real relay (outbox_relay.process_one_outbox_row), the real gate, the real vault, the real bank stand-in and the
real database, and lets one seed decide which faults happen where:

- a request to the bank is lost before it arrives;
- it arrives and the bank pays, but the answer is lost on the way back;
- it arrives twice;
- a worker crashes in the middle of its work (its task is cancelled at a random point, and its lease has to run
  out before another worker may take the row);
- three workers race for the same rows, in an order the seed picks.

Then the network is healed, the rows are drained, the nightly reconciliation runs, and the invariants are checked
against the bank's own records:

1. no refund is paid twice: per invoice, the bank paid exactly what the books posted;
2. no invoice is refunded past what was charged;
3. every refund row finished (COMMITTED, FAILED_TERMINAL or NEEDS_HUMAN), and COMMITTED exactly when the bank
   holds a succeeded refund for it;
4. the audit log's hash chain and both signatures check.

Real timing (the database, the network, the event loop) is not under the seed's control, so a seed decides the
faults, but a run is not repeated bit for bit as in proof/dst.py. tests/test_v6_proofs.py runs a few seeds;
`DST_REAL_SEEDS=300 pytest tests/test_dst_real.py` runs many and writes results/dst_real.json.
"""
from __future__ import annotations

import asyncio
import random
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import httpx

TERMINAL = {"COMMITTED", "FAILED_TERMINAL", "NEEDS_HUMAN"}


class FaultyBank(httpx.AsyncBaseTransport):
    """The real bank behind a network that loses, duplicates and delays, as the seed decides."""

    def __init__(self, rnd: random.Random, inner: httpx.AsyncBaseTransport, faults: Counter, *, rate: float = 0.35):
        self.rnd, self.inner, self.faults, self.rate = rnd, inner, faults, rate
        self.healed = False

    def _copy(self, request: httpx.Request) -> httpx.Request:
        return httpx.Request(request.method, request.url, headers=request.headers, content=request.content)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.healed:
            return await self.inner.handle_async_request(request)
        roll = self.rnd.random()
        if roll < self.rate * 0.3:
            self.faults["request_lost"] += 1
            raise httpx.ConnectError("dst: the request was lost")
        if roll < self.rate * 0.6:
            answer = await self.inner.handle_async_request(self._copy(request))
            await answer.aread()
            self.faults["answer_lost"] += 1
            raise httpx.ReadTimeout("dst: the bank acted but its answer was lost")
        if roll < self.rate * 0.8:
            first = await self.inner.handle_async_request(self._copy(request))
            await first.aread()
            self.faults["duplicated"] += 1
            return await self.inner.handle_async_request(self._copy(request))
        if roll < self.rate:
            self.faults["slow"] += 1
            await asyncio.sleep(self.rnd.uniform(0.0, 0.05))
        return await self.inner.handle_async_request(request)


@dataclass
class SeedResult:
    seed: int
    refunds: int
    steps: int
    faults: dict[str, int]
    outcomes: dict[str, int]
    violations: list[str] = field(default_factory=list)


async def run_seed(seed: int, *, pool, guard, bank_url: str, bank_key: str, admin_dsn: str, audit_public_keys: str,
                   steps: int = 15) -> SeedResult:
    """One seeded run over the real code. The state must be clean (the tests' reset) before it starts."""
    import psycopg

    from audit_ledger import verify_all_audit_streams
    from money.reconcile import reconcile
    from outbox_relay import process_one_outbox_row
    from policy_gate import PolicyViolationError, enqueue_refund_with_policy_gate
    from tests.conftest import seed_invoice

    rnd = random.Random(seed)  # nosec B311 - seeded, for test data and simulation, not secrets
    faults: Counter = Counter()
    outcomes: Counter = Counter()
    invoices = [f"inv-dst-{seed}-{i}" for i in range(rnd.randint(1, 3))]
    for inv in invoices:
        await seed_invoice(pool, inv, inv.replace("inv", "disp"), 6_000)
    made = 0
    for n in range(rnd.randint(3, 8)):
        inv = rnd.choice(invoices)
        try:
            await enqueue_refund_with_policy_gate(
                pool, guard, user_id="alice", agent_id="refund_bot", policy_id="default",
                dispute_id=inv.replace("inv", "disp"), invoice_id=inv, request_id=f"req-dst-{seed}-{n}",
                amount_cents=rnd.randint(1, 40) * 100)
            made += 1
        except PolicyViolationError:
            outcomes["refused_by_the_gate"] += 1  # e.g. more than is left on the invoice: refused before any money

    inner = httpx.AsyncHTTPTransport()
    network = FaultyBank(rnd, inner, faults)

    async def heal(bank: httpx.AsyncClient) -> None:
        for _ in range(80):  # the network is reliable now: everything must finish
            await asyncio.sleep(0.05)
            with psycopg.connect(admin_dsn) as conn:
                row = conn.execute("SELECT count(*) FROM agent.refund_outbox WHERE status NOT IN "
                                   "('COMMITTED', 'FAILED_TERMINAL', 'NEEDS_HUMAN')").fetchone()
            if not (row and row[0]):
                return
            outcomes[await process_one_outbox_row(pool, bank, "healer", lease_s=0.3, base_backoff_s=0.01)] += 1

    async with httpx.AsyncClient(base_url=bank_url, transport=network, timeout=5.0) as bank:
        for _ in range(steps):
            worker = f"w{rnd.randint(1, 3)}"
            crash_after = rnd.uniform(0.002, 0.05) if rnd.random() < 0.2 else None
            try:
                work = process_one_outbox_row(pool, bank, worker, lease_s=0.3, base_backoff_s=0.01)
                outcomes[await asyncio.wait_for(work, crash_after) if crash_after else await work] += 1
            except TimeoutError:
                faults["worker_crashed"] += 1
            await asyncio.sleep(rnd.uniform(0.0, 0.02))
        network.healed = True
        await heal(bank)
        report = await reconcile(pool, bank, api_key=bank_key)  # the nightly job: settles what the bank did
        outcomes.update({f"reconcile_{k}": len(v) for k, v in report.items() if v})
        await heal(bank)  # rows the reconciliation sent again
    await inner.aclose()
    return SeedResult(seed, made, steps, dict(faults), dict(outcomes),
                      await _violations(admin_dsn, pool, audit_public_keys, verify_all_audit_streams))


async def _violations(admin_dsn: str, pool, audit_public_keys: str, verify_all) -> list[str]:
    import psycopg
    found = []
    with psycopg.connect(admin_dsn) as conn:
        q = conn.execute
        for inv, bank, books in q(
                "SELECT c.invoice_id, COALESCE((SELECT sum(r.amount_cents) FROM billing.refunds r WHERE r.invoice_id = "
                "c.invoice_id AND r.state = 'succeeded' AND r.channel = 'api'), 0), COALESCE((SELECT sum(t.amount_cents) "
                "FROM agent.ledger_transfers t WHERE t.debit_account = 'invoice:' || c.invoice_id AND t.state = 'POSTED' "
                "AND t.source = 'agent'), 0) FROM billing.charges c").fetchall():
            if int(bank) != int(books):
                found.append(f"{inv}: the bank paid {bank}, the books posted {books}")
        for inv, paid, charged in q("SELECT c.invoice_id, sum(r.amount_cents), c.amount_cents FROM billing.charges c "
                                    "JOIN billing.refunds r USING (invoice_id) WHERE r.state <> 'failed' "
                                    "GROUP BY 1, 3 HAVING sum(r.amount_cents) > c.amount_cents").fetchall():
            found.append(f"{inv}: refunded {paid} of {charged}")
        for row_id, status, paid in q(
                "SELECT o.id, o.status, EXISTS (SELECT 1 FROM billing.refunds r WHERE r.idempotency_key = "
                "o.idempotency_key AND r.state = 'succeeded') FROM agent.refund_outbox o").fetchall():
            if status not in TERMINAL:
                found.append(f"{row_id}: stuck in {status}")
            elif (status == "COMMITTED") != bool(paid):
                found.append(f"{row_id}: {status} but the bank {'paid' if paid else 'did not pay'}")
    try:
        await verify_all(pool, audit_public_keys)
    except AssertionError as exc:
        found.append(f"audit log: {exc}")
    return found


def summary(results: list[SeedResult]) -> dict[str, Any]:
    faults: Counter = Counter()
    outcomes: Counter = Counter()
    for r in results:
        faults.update(r.faults)
        outcomes.update(r.outcomes)
    return {"seeds": len(results), "refunds": sum(r.refunds for r in results),
            "worker_steps": sum(r.steps for r in results), "faults": dict(faults), "outcomes": dict(outcomes),
            "failing_seeds": [{"seed": r.seed, "violations": r.violations} for r in results if r.violations]}
