"""Many seeds of proof/dst_real.py, only when asked: DST_REAL_SEEDS=300 pytest tests/test_dst_real.py

Writes results/dst_real.json. Each seed starts from a clean state, like every test.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

SEEDS = int(os.environ.get("DST_REAL_SEEDS", "0"))


@pytest.mark.skipif(not SEEDS, reason="set DST_REAL_SEEDS to run many seeds over the real code")
async def test_many_seeds_over_the_real_code(db_pool, fga_env, audit_key):
    from proof.dst_real import run_seed, summary
    from tests.conftest import ADMIN_DSN, BANK_KEY, BILLING_DIRECT, reset_all
    started, results = time.time(), []
    for seed in range(SEEDS):
        reset_all()
        results.append(await run_seed(seed, pool=db_pool, guard=fga_env["guard"], bank_url=BILLING_DIRECT,
                                      bank_key=BANK_KEY, admin_dsn=ADMIN_DSN, audit_public_keys=audit_key))
    out = {**summary(results), "minutes": round((time.time() - started) / 60, 1)}
    Path(__file__).resolve().parents[1].joinpath("results", "dst_real.json").write_text(json.dumps(out, indent=1) + "\n")
    assert out["failing_seeds"] == []
