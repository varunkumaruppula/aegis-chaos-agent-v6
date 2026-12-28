from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections import defaultdict

import httpx
import psycopg
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

# Demo values for the local test stack only (tools/gen_test_keys.py). Never real secrets.
os.environ.setdefault("AEGIS_ED25519_SEED_HEX", "0102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f20")
os.environ.setdefault("AEGIS_MLDSA_SEED_HEX", "2122232425262728292a2b2c2d2e2f303132333435363738393a3b3c3d3e3f40")
os.environ.setdefault("AEGIS_MASTER_KEY_HEX", "a1a2a3a4a5a6a7a8a9aaabacadaeafb0b1b2b3b4b5b6b7b8b9babbbcbdbebfc0")
os.environ.setdefault("NO_PROXY", "localhost,127.0.0.1")

from approvals import new_approval, record_approval, sign_approval  # noqa: E402
from audit_ledger import audit_public_key_hex  # noqa: E402
from openfga_client import FGA_MODEL_JSON, OpenFgaGuard  # noqa: E402
from people.webauthn import SoftwarePasskey  # noqa: E402

ADMIN_DSN = "postgresql://app:app@localhost:5432/agentdb"
APP_DSN = "postgresql://aegis_app:aegis_app_pw@localhost:5432/agentdb"
PRIVACY_DSN = "postgresql://privacy_officer:privacy_officer_pw@localhost:5432/agentdb"
MODEL_RISK_DSN = "postgresql://model_risk:model_risk_pw@localhost:5432/agentdb"
TOXI = "http://localhost:8474"
FGA_DIRECT = "http://localhost:8080"
FGA_PROXY = "http://localhost:18080"
BILLING_DIRECT = "http://localhost:9000"
BILLING_PROXY_A = "http://localhost:19000"
BILLING_PROXY_B = "http://localhost:19001"
VAULT = "http://localhost:9100"
VAULT_PROXY = "http://localhost:19100"
KMS = "http://localhost:9200"
WITNESS = "http://localhost:9300"
BANK_KEY = "sk_test_aegis_merchant_demo"
BANK_AUTH = {"Authorization": f"Bearer {BANK_KEY}"}

_EXPORTER = InMemorySpanExporter()
_PROVIDER = TracerProvider()
_PROVIDER.add_span_processor(SimpleSpanProcessor(_EXPORTER))
_TRACER = _PROVIDER.get_tracer("aegis.chaos.agent")


def spans_by_name(exporter: InMemorySpanExporter) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for s in exporter.get_finished_spans():
        grouped[s.name].append(dict(s.attributes or {}))
    return dict(grouped)


async def _bootstrap_checkpointer_tables() -> None:
    """Run LangGraph checkpoint DDL once as admin, then grant DML to least-privilege aegis_app."""
    admin_pool = AsyncConnectionPool(conninfo=ADMIN_DSN, min_size=1, max_size=2, open=False,
                                     kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
    await admin_pool.open(wait=True)
    try:
        await AsyncPostgresSaver(admin_pool).setup()
        async with admin_pool.connection() as conn:
            await conn.execute("GRANT USAGE ON SCHEMA public TO aegis_app")
            await conn.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO aegis_app")
    finally:
        await admin_pool.close()


@pytest.fixture(scope="session", autouse=True)
def wait_for_services():
    deadline = time.time() + 60.0
    last_err = ""
    while time.time() < deadline:
        try:
            with psycopg.connect(ADMIN_DSN, connect_timeout=2) as conn:
                conn.execute("SELECT 1")
            httpx.get(f"{FGA_DIRECT}/healthz", timeout=2.0).raise_for_status()
            httpx.get(f"{BILLING_DIRECT}/health", timeout=2.0).raise_for_status()
            httpx.get(f"{TOXI}/version", timeout=2.0).raise_for_status()
            httpx.get(f"{WITNESS}/health", timeout=2.0).raise_for_status()
            vault = httpx.get(f"{VAULT}/health", timeout=2.0).json()
            if not vault["has_key"]:
                raise RuntimeError(f"the vault has no signing key: {vault['why_no_key']}")
            asyncio.run(_bootstrap_checkpointer_tables())
            return
        except Exception as exc:
            last_err = str(exc)
            time.sleep(0.5)
    raise RuntimeError(f"Services did not become ready within 60s: {last_err}")


RESET_TABLES = (
    "agent.refund_outbox, agent.approvals, agent.approver_keys, agent.invoices, agent.tickets, agent.documents, "
    "agent.velocity_buckets, agent.audit_ledger, agent.subject_keys, agent.brakes, agent.approval_requests, "
    "agent.ledger_accounts, agent.ledger_transfers, agent.review_queue, agent.appeals, agent.bank_events_seen, "
    "agent.bank_object_state, agent.bank_disputes, agent.reconciliation_runs, agent.bulk_mandates, "
    "agent.bulk_mandate_uses, agent.customer_keys, agent.mandates_used, agent.lessons, agent.shadow_decisions, agent.decisions, "
    "agent.photo_hashes, agent.rule_sets, agent.billing_error_notices, agent.audit_checkpoints, "
    "agent.engineering_alerts, agent.job_runs, agent.mystery_shoppers, agent.regz_alarms, agent.customer_questions, "
    "agent.runtime_flags, agent.drills, "
    "billing.refunds, billing.refund_fences, billing.request_telemetry, billing.charges, billing.events, "
    "billing.disputes, billing.rdr_rules, vault.issued_slips, vault.used_approvals, vault.used_bulk"
)


@pytest.fixture(autouse=True)
def reset_environment():
    reset_all()
    yield
    httpx.post(f"{TOXI}/reset", timeout=5.0)


def reset_all() -> None:
    """Everything back to empty: the database, the proxies, the witness and the bank's feed."""
    _EXPORTER.clear()
    httpx.post(f"{TOXI}/reset", timeout=5.0).raise_for_status()
    httpx.post(
        f"{TOXI}/populate",
        json=[
            {"name": "openfga_api", "listen": "0.0.0.0:18080", "upstream": "openfga:8080", "enabled": True},
            {"name": "billing_proxy_a", "listen": "0.0.0.0:19000", "upstream": "billing:9000", "enabled": True},
            {"name": "billing_proxy_b", "listen": "0.0.0.0:19001", "upstream": "billing:9000", "enabled": True},
            {"name": "vault_proxy", "listen": "0.0.0.0:19100", "upstream": "vault:9100", "enabled": True},
        ],
        timeout=5.0,
    ).raise_for_status()

    # Admin-only test reset: temporarily bypass WORM truncate trigger + RESTART IDENTITY cleanly
    with psycopg.connect(ADMIN_DSN) as conn:
        with conn.transaction():
            conn.execute("ALTER TABLE agent.audit_ledger DISABLE TRIGGER trg_audit_ledger_worm_truncate")
            conn.execute(f"TRUNCATE {RESET_TABLES} RESTART IDENTITY CASCADE")
            conn.execute("ALTER TABLE agent.audit_ledger ENABLE TRIGGER trg_audit_ledger_worm_truncate")
            conn.execute("ALTER SEQUENCE agent.fence_token_seq RESTART WITH 1")
            # The agent's saved conversations too: a test must never resume another test's (or run's) thread.
            if conn.execute("SELECT to_regclass('public.checkpoints')").fetchone()[0]:
                conn.execute("TRUNCATE checkpoints, checkpoint_blobs, checkpoint_writes")
    httpx.post(f"{WITNESS}/admin/reset", timeout=5.0).raise_for_status()
    httpx.post(f"{BILLING_DIRECT}/admin/feed_chaos", json={}, headers=BANK_AUTH, timeout=5.0).raise_for_status()


async def seed_invoice(pool, invoice_id: str, dispute_id: str, paid_cents: int, status: str = "OPEN", *,
                       customer_ref: str = "cust-unknown", card_closed: bool = False, card: str = "card-unknown",
                       ip: str | None = None, device: str | None = None, account: str | None = None,
                       settled_days_ago: int = 0) -> None:
    """The invoice on the agent's side and the card charge on the bank's side."""
    async with pool.connection() as conn:
        await conn.execute("INSERT INTO agent.invoices (invoice_id, dispute_id, paid_cents, dispute_status, "
                           "customer_ref) VALUES (%s, %s, %s, %s, %s)",
                           (invoice_id, dispute_id, paid_cents, status, customer_ref))
        await conn.commit()
    with psycopg.connect(ADMIN_DSN) as conn:
        conn.execute("INSERT INTO billing.charges (charge_id, invoice_id, dispute_id, amount_cents, card_fingerprint, "
                     "ip_address, device_id, account_ref, settled_at, card_closed) VALUES (%s, %s, %s, %s, %s, %s, %s, "
                     "%s, now() - make_interval(days => %s), %s)",
                     (f"ch_{invoice_id}", invoice_id, dispute_id, paid_cents, card, ip, device, account,
                      settled_days_ago, card_closed))


class ApproverDevice:
    """A manager's own device in the tests. It holds the private key; the app only ever sees signatures."""

    def __init__(self, approver_id: str, key: Ed25519PrivateKey):
        self.approver_id = approver_id
        self._key = key

    def sign_bytes(self, message: bytes) -> str:
        return self._key.sign(message).hex()

    async def approve(self, pool, guard, *, dispute_id: str, invoice_id: str, request_id: str, amount_cents: int,
                      ttl_seconds: int = 300, policy_id: str = "default", initiator_id: str = "alice") -> str:
        approval = new_approval(dispute_id=dispute_id, invoice_id=invoice_id, request_id=request_id,
                                amount_cents=amount_cents, approver_id=self.approver_id, ttl_seconds=ttl_seconds,
                                initiator_id=initiator_id)
        return await record_approval(pool, guard, approval, sign_approval(self._key, approval), policy_id=policy_id)


class PasskeyApprover:
    """A manager whose approvals come from a passkey on their phone (a software stand-in)."""

    def __init__(self, approver_id: str, passkey: SoftwarePasskey):
        self.approver_id, self.passkey = approver_id, passkey

    async def approve(self, pool, guard, *, dispute_id: str, invoice_id: str, request_id: str, amount_cents: int,
                      policy_id: str = "default", initiator_id: str = "alice", **assertion_kwargs) -> str:
        approval = new_approval(dispute_id=dispute_id, invoice_id=invoice_id, request_id=request_id,
                                amount_cents=amount_cents, approver_id=self.approver_id, initiator_id=initiator_id)
        assertion = self.passkey.sign(approval.challenge(), **assertion_kwargs)
        return await record_approval(pool, guard, approval, "", policy_id=policy_id, webauthn_json=assertion.to_json())


def register_device(approver_id: str, limit_cents: int = 200_000) -> ApproverDevice:
    """An administrator registers the public half; the app cannot write that table."""
    key = Ed25519PrivateKey.generate()
    with psycopg.connect(ADMIN_DSN) as conn:
        conn.execute("INSERT INTO agent.approver_keys (approver_id, public_key_hex, limit_cents) VALUES (%s, %s, %s)",
                     (approver_id, key.public_key().public_bytes_raw().hex(), limit_cents))
    return ApproverDevice(approver_id, key)


@pytest.fixture
def bob_device():
    return register_device("bob_mgr")


@pytest.fixture
def carol_device():
    return register_device("carol_mgr")


@pytest.fixture
def dave_device():
    """A director: a higher limit, for bulk mandates."""
    return register_device("dave_dir", limit_cents=5_000_000)


@pytest.fixture
def erin_passkey():
    passkey = SoftwarePasskey()
    with psycopg.connect(ADMIN_DSN) as conn:
        conn.execute("INSERT INTO agent.approver_keys (approver_id, key_type, public_key_hex, rp_id) "
                     "VALUES ('erin_mgr', 'webauthn-es256', %s, %s)", (passkey.public_key_hex(), passkey.rp_id))
    return PasskeyApprover("erin_mgr", passkey)


@pytest.fixture
def audit_key() -> str:
    """The audit log's PUBLIC keys, which are all a check of the log needs."""
    return audit_public_key_hex()


@pytest.fixture
def witness_key() -> str:
    return httpx.get(f"{WITNESS}/public-key", timeout=5.0).json()["witness_key_hex"]


@pytest.fixture
def otel_tracer():
    return _TRACER, _EXPORTER


@pytest_asyncio.fixture
async def db_pool():
    """Runtime pool runs strictly as least-privilege aegis_app (NOT superuser)."""
    pool = AsyncConnectionPool(conninfo=APP_DSN, min_size=2, max_size=24, open=False)
    await pool.open(wait=True)
    try:
        yield pool
    finally:
        await pool.close()


@pytest_asyncio.fixture
async def pg_checkpointer():
    """LangGraph checkpointer also runs as least-privilege aegis_app."""
    ckpt_pool = AsyncConnectionPool(conninfo=APP_DSN, min_size=1, max_size=5, open=False,
                                    kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
    await ckpt_pool.open(wait=True)
    try:
        yield AsyncPostgresSaver(ckpt_pool)
    finally:
        await ckpt_pool.close()


LIMIT_2000 = {"name": "within_limit", "context": {"limit_cents": 200_000}}
LIMIT_50000 = {"name": "within_limit", "context": {"limit_cents": 5_000_000}}


@pytest_asyncio.fixture
async def fga_env(db_pool):
    with httpx.Client(base_url=FGA_DIRECT, timeout=5.0) as c:
        store_id = c.post("/stores", json={"name": f"chaos-{uuid.uuid4().hex[:8]}"}).json()["id"]
        model_id = c.post(f"/stores/{store_id}/authorization-models", json=FGA_MODEL_JSON).json()[
            "authorization_model_id"
        ]
        tuples = [
            {"user": "user:alice", "relation": "member", "object": "group:tier1_support"},
            {"user": "group:tier1_support#member", "relation": "member", "object": "group:support_all"},
            {"user": "user:alice", "relation": "member", "object": "group:vip_pricing"},
            {"user": "user:bob_mgr", "relation": "member", "object": "group:finance_approvers"},
            {"user": "user:carol_mgr", "relation": "member", "object": "group:finance_approvers"},
            {"user": "user:erin_mgr", "relation": "member", "object": "group:finance_approvers"},
            {"user": "user:dave_dir", "relation": "member", "object": "group:directors"},
            {"user": "group:support_all#member", "relation": "viewer", "object": "folder:support_kb"},
            {"user": "agent:refund_bot", "relation": "agent_scope", "object": "folder:support_kb"},
            {"user": "group:vip_pricing#member", "relation": "viewer", "object": "folder:vip_pricing_kb"},
            {"user": "agent:refund_bot", "relation": "agent_scope", "object": "folder:vip_pricing_kb"},
            {"user": "group:finance_approvers#member", "relation": "viewer", "object": "folder:finance_secret"},
            {"user": "agent:refund_bot", "relation": "agent_scope", "object": "folder:finance_secret"},
            {"user": "group:support_all#member", "relation": "initiator", "object": "refund_policy:default"},
            {"user": "group:finance_approvers#member", "relation": "initiator", "object": "refund_policy:default"},
            {"user": "group:finance_approvers#member", "relation": "approver", "object": "refund_policy:default",
             "condition": LIMIT_2000},
            {"user": "group:directors#member", "relation": "approver", "object": "refund_policy:default",
             "condition": LIMIT_50000},
            {"user": "agent:refund_bot", "relation": "executor", "object": "refund_policy:default"},
            {"user": "folder:vip_pricing_kb", "relation": "parent", "object": "document:vip-0"},
        ]
        for i in range(30):
            tuples.append({"user": "folder:finance_secret", "relation": "parent", "object": f"document:fin-{i}"})
            tuples.append({"user": "folder:support_kb", "relation": "parent", "object": f"document:sup-{i}"})

        for start in range(0, len(tuples), 40):
            c.post(
                f"/stores/{store_id}/write",
                json={"authorization_model_id": model_id, "writes": {"tuple_keys": tuples[start : start + 40]}},
            ).raise_for_status()

    async with db_pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(
                "INSERT INTO agent.documents (doc_id, folder_id, content, relevance_score) VALUES (%s, %s, %s, %s)",
                ("vip-0", "vip_pricing_kb", "INTERNAL_SECRET_CODE_991: VIP pricing override", 0.90),
            )
            for i in range(30):
                await conn.execute(
                    "INSERT INTO agent.documents (doc_id, folder_id, content, relevance_score) VALUES (%s, %s, %s, %s)",
                    (f"fin-{i}", "finance_secret", f"TOP_SECRET_MARGIN_{i}", 0.99 - i * 0.001),
                )
                await conn.execute(
                    "INSERT INTO agent.documents (doc_id, folder_id, content, relevance_score) VALUES (%s, %s, %s, %s)",
                    (f"sup-{i}", "support_kb", f"Support FAQ {i}", 0.80 - i * 0.001),
                )

    guard = OpenFgaGuard(FGA_PROXY, store_id, model_id, timeout_s=1.0)
    try:
        yield {"store_id": store_id, "model_id": model_id, "guard": guard}
    finally:
        await guard.aclose()
        httpx.delete(f"{FGA_DIRECT}/stores/{store_id}", timeout=5.0)
