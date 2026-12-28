"""Deterministic simulation of the relay protocol (idea 15), in the spirit of FoundationDB's and TigerBeetle's.

The same protocol as proof/relay.tla, but bigger and longer: many refunds, several workers, thousands of random
runs, each driven by one seed. Every run is fully determined by its seed (one random generator decides every
step: which worker moves, which message is lost, duplicated or delayed, when a lease runs out), so a failing seed
replays the exact same failure. After every step the invariants are checked; at the end, the network is made
reliable and every refund must finish (nothing gets stuck).

This is a model of the protocol, not the running code. Its partner, proof/dst_real.py, injects seeded faults into
the real relay, gate, vault, bank stand-in and database. The model and TLC catch design mistakes; the real-code
runs and tests catch coding mistakes.

    python proof/dst.py [seeds] [steps]          # healthy protocol: must find nothing
    python proof/dst.py 200 400 unfenced         # planted bug: must find a failing seed and replay it
"""
from __future__ import annotations

import hashlib
import json
import random
import sys
from dataclasses import dataclass, field


@dataclass
class Row:
    status: str = "PENDING"
    fence: int = 0
    ever_committed: bool = False


@dataclass
class World:
    rows: int
    workers: int
    unfenced: bool = False
    bank_ignores_key: bool = False
    out: dict[int, Row] = field(default_factory=dict)
    wstate: dict[int, tuple] = field(default_factory=dict)  # worker -> (state, row, fence)
    net: list[tuple] = field(default_factory=list)          # (kind, worker, row, fence)
    bank_max: dict[int, int] = field(default_factory=dict)
    payments: dict[int, int] = field(default_factory=dict)
    trace: list[str] = field(default_factory=list)
    next_fence: int = 0  # one global sequence, like agent.fence_token_seq: a fence number is never reused

    def new_fence(self) -> int:
        self.next_fence += 1
        return self.next_fence

    def __post_init__(self):
        self.out = {r: Row() for r in range(self.rows)}
        self.wstate = {w: ("idle", None, 0) for w in range(self.workers)}

    # -- the moves, as in relay.tla --
    def moves(self, faults: bool) -> list[tuple]:
        m = []
        for w, (st, r, f) in self.wstate.items():
            if st == "idle":
                m += [("claim", w, r2) for r2, row in self.out.items() if row.status in ("PENDING", "INFLIGHT")]
            elif st == "sent":
                if any(x[0] in ("ok", "rej") and x[1] == w and x[2] == r and x[3] == f for x in self.net):
                    m.append(("answer", w))
                if faults:
                    m.append(("timeout", w))
            else:
                m.append(("finish", w))
        m += [("bank", i) for i, x in enumerate(self.net) if x[0] == "post"]
        if faults:
            m += [("lose", i) for i in range(len(self.net))] + [("dup", i) for i, x in enumerate(self.net) if x[0] == "post"]
        m += [("settle", r) for r, row in self.out.items() if row.status == "PARKED"]
        return m

    def step(self, mv: tuple) -> None:
        self.trace.append(repr(mv))
        kind = mv[0]
        COVERAGE[kind] = COVERAGE.get(kind, 0) + 1
        if kind == "claim" and self.out[mv[2]].status == "INFLIGHT":
            COVERAGE["takeover_of_a_stalled_worker"] = COVERAGE.get("takeover_of_a_stalled_worker", 0) + 1
        if kind == "claim":
            _, w, r = mv
            row = self.out[r]
            row.fence = self.new_fence()
            row.status = "INFLIGHT"
            self.wstate[w] = ("sent", r, row.fence)
            self.net.append(("post", w, r, row.fence))
        elif kind == "bank":
            _, w, r, f = self.net.pop(mv[1])
            if f < self.bank_max.get(r, 0):
                COVERAGE["bank_refused_a_stale_fence"] = COVERAGE.get("bank_refused_a_stale_fence", 0) + 1
                self.net.append(("rej", w, r, f))
            else:
                self.bank_max[r] = f
                if self.payments.get(r, 0) == 0 or self.bank_ignores_key:
                    self.payments[r] = self.payments.get(r, 0) + 1
                self.net.append(("ok", w, r, f))
        elif kind == "lose":
            self.net.pop(mv[1])
        elif kind == "dup":
            self.net.append(self.net[mv[1]])
        elif kind == "answer":
            w = mv[1]
            st, r, f = self.wstate[w]
            i = next(i for i, x in enumerate(self.net) if x[0] in ("ok", "rej") and x[1] == w and x[2] == r and x[3] == f)
            ans = self.net.pop(i)[0]
            self.wstate[w] = ("paid" if ans == "ok" else "rejected", r, f)
        elif kind == "timeout":
            st, r, f = self.wstate[mv[1]]
            self.wstate[mv[1]] = ("no_answer", r, f)
        elif kind == "finish":
            w = mv[1]
            st, r, f = self.wstate[w]
            row = self.out[r]
            mine = self.unfenced or row.fence == f
            if not mine:
                COVERAGE["stale_worker_write_refused"] = COVERAGE.get("stale_worker_write_refused", 0) + 1
            if st == "paid" and mine:
                row.status, row.fence, row.ever_committed = "COMMITTED", self.new_fence(), True
            elif st == "no_answer" and mine:
                row.status, row.fence = "PARKED", self.new_fence()
            self.wstate[w] = ("idle", None, 0)
        elif kind == "settle":
            row = self.out[mv[1]]
            if self.payments.get(mv[1], 0) > 0:
                row.status, row.fence, row.ever_committed = "COMMITTED", self.new_fence(), True
            else:
                COVERAGE["sent_again"] = COVERAGE.get("sent_again", 0) + 1
                row.status = "PENDING"  # the bank never saw it: safe to send again under the same key

    def broken(self) -> str | None:
        for r, row in self.out.items():
            if self.payments.get(r, 0) > 1:
                return f"refund {r} paid {self.payments[r]} times"
            if row.status == "COMMITTED" and not self.payments.get(r):
                return f"refund {r} marked done but never paid"
            if row.ever_committed and row.status != "COMMITTED":
                return f"refund {r} was done, then a stale worker changed it to {row.status}"
        return None

    def fingerprint(self) -> str:
        return hashlib.sha256("\n".join(self.trace).encode()).hexdigest()[:16]


COVERAGE: dict[str, int] = {}


def run(seed: int, steps: int, *, rows: int = 10, workers: int = 5, **bugs) -> tuple[str | None, str]:
    rng = random.Random(seed)
    w = World(rows, workers, **bugs)
    for _ in range(steps):
        moves = w.moves(faults=True)
        if not moves:
            break
        w.step(rng.choice(moves))
        if (why := w.broken()) is not None:
            return why, w.fingerprint()
    for _ in range(steps * 20):  # faults stop: everything must finish
        if all(row.status == "COMMITTED" for row in w.out.values()):
            return None, w.fingerprint()
        moves = w.moves(faults=False)
        if not moves:
            break
        w.step(rng.choice(moves))
        if (why := w.broken()) is not None:
            return why, w.fingerprint()
    stuck = [r for r, row in w.out.items() if row.status != "COMMITTED"]
    return (f"stuck after the faults stopped: {stuck}" if stuck else None), w.fingerprint()


def campaign(seeds: int, steps: int, **bugs) -> dict:
    COVERAGE.clear()
    for seed in range(seeds):
        why, fp = run(seed, steps, **bugs)
        if why is not None:
            again, fp2 = run(seed, steps, **bugs)
            return {"seeds_run": seed + 1, "failure": why, "seed": seed, "replays_identically": (again, fp2) == (why, fp)}
    return {"seeds_run": seeds, "failure": None, "steps": sum(v for k, v in COVERAGE.items() if " " not in k and
                                                                 "_" not in k), "what_happened": dict(sorted(COVERAGE.items()))}


if __name__ == "__main__":
    seeds = int(sys.argv[1]) if len(sys.argv) > 1 else 2000
    steps = int(sys.argv[2]) if len(sys.argv) > 2 else 400
    bug = sys.argv[3] if len(sys.argv) > 3 else ""
    print(json.dumps(campaign(seeds, steps, unfenced=bug == "unfenced", bank_ignores_key=bug == "no_key"), indent=1))
