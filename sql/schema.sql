CREATE SCHEMA IF NOT EXISTS agent;
CREATE SCHEMA IF NOT EXISTS billing;
CREATE SCHEMA IF NOT EXISTS vault;

-- Demo passwords for the local test stack only. A real deployment takes them from a secret store.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aegis_app') THEN
        CREATE ROLE aegis_app LOGIN PASSWORD 'aegis_app_pw';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'billing_app') THEN
        CREATE ROLE billing_app LOGIN PASSWORD 'billing_app_pw';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vault_app') THEN
        CREATE ROLE vault_app LOGIN PASSWORD 'vault_app_pw';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'privacy_officer') THEN
        CREATE ROLE privacy_officer LOGIN PASSWORD 'privacy_officer_pw';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'model_risk') THEN
        CREATE ROLE model_risk LOGIN PASSWORD 'model_risk_pw';
    END IF;
END
$$;

CREATE SEQUENCE IF NOT EXISTS agent.fence_token_seq START 1;

-- Authoritative invoice ledger
CREATE TABLE agent.invoices (
    invoice_id      TEXT PRIMARY KEY,
    dispute_id      TEXT NOT NULL,
    paid_cents      INT NOT NULL CHECK (paid_cents > 0),
    dispute_status  TEXT NOT NULL CHECK (dispute_status IN ('OPEN', 'PENDING_REVIEW', 'CLOSED')),
    customer_ref    TEXT NOT NULL DEFAULT 'cust-unknown'
);

-- Postgres-backed knowledge corpus
CREATE TABLE agent.documents (
    doc_id           TEXT PRIMARY KEY,
    folder_id        TEXT NOT NULL,
    content          TEXT NOT NULL,
    relevance_score  DOUBLE PRECISION NOT NULL DEFAULT 0.5
);
CREATE INDEX idx_documents_folder_score ON agent.documents (folder_id, relevance_score DESC);

-- Idea 31: one data key per customer, wrapped with the master key. Deleting the row forgets the customer:
-- their ticket text stays in the database but can never be read again. Only privacy_officer may delete.
CREATE TABLE agent.subject_keys (
    customer_ref     TEXT PRIMARY KEY,
    wrapped_key_hex  TEXT NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Customer tickets. v5: the free text stays here, so the agent's saved memory holds only the ticket's id.
-- v6: card numbers are removed before storing (idea 5), and the text is encrypted with the customer's key (idea 31).
CREATE TABLE agent.tickets (
    ticket_id     TEXT PRIMARY KEY,
    customer_ref  TEXT NOT NULL,
    text_enc_hex  TEXT NOT NULL,
    nonce_hex     TEXT NOT NULL,
    channel       TEXT NOT NULL DEFAULT 'customer' CHECK (channel IN ('customer', 'agent_mandate', 'mystery_shopper')),
    received_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- O(1) Postgres-clock Continuous Token Buckets (autonomous sub-cap spend ONLY)
CREATE TABLE agent.velocity_buckets (
    scope_key          TEXT PRIMARY KEY,
    tokens_cents       DOUBLE PRECISION NOT NULL CHECK (tokens_cents >= 0),
    last_refill_epoch  DOUBLE PRECISION NOT NULL
);

-- Idea 13: the brake. While a row is engaged, no refund moves without a person.
CREATE TABLE agent.brakes (
    scope        TEXT PRIMARY KEY,
    engaged_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    reason       TEXT NOT NULL,
    released_by  TEXT,
    released_at  TIMESTAMPTZ
);

-- Approvers' public keys. Only an administrator writes them; the app may read them and nothing else.
-- Idea 4: a key is either an Ed25519 device key or a WebAuthn passkey (ES256, P-256 point, 130 hex chars).
CREATE TABLE agent.approver_keys (
    approver_id     TEXT PRIMARY KEY,
    key_type        TEXT NOT NULL DEFAULT 'ed25519' CHECK (key_type IN ('ed25519', 'webauthn-es256')),
    public_key_hex  TEXT NOT NULL,
    rp_id           TEXT,
    limit_cents     BIGINT NOT NULL DEFAULT 200000 CHECK (limit_cents >= 0),  -- the vault's own per-manager ceiling
    revoked_at      TIMESTAMPTZ,
    CHECK ((key_type = 'ed25519' AND length(public_key_hex) = 64)
        OR (key_type = 'webauthn-es256' AND length(public_key_hex) = 130 AND rp_id IS NOT NULL))
);

-- Idea 35 and 21: approval requests are assigned at random; a few are fire drills that must be refused.
CREATE TABLE agent.approval_requests (
    request_ref         TEXT PRIMARY KEY,
    dispute_id          TEXT NOT NULL,
    invoice_id          TEXT NOT NULL,
    request_id          TEXT NOT NULL,
    amount_cents        INT NOT NULL CHECK (amount_cents > 0),
    initiator_id        TEXT NOT NULL,
    assigned_to         TEXT[] NOT NULL,
    is_drill            BOOLEAN NOT NULL DEFAULT false,
    facts_json          TEXT NOT NULL,
    ai_suggestion_json  TEXT,
    manager_first_call  TEXT,          -- idea 21: the manager's own call, recorded before the AI's suggestion is shown
    ai_shown_at         TIMESTAMPTZ,
    status              TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'APPROVED', 'REFUSED', 'DRILL_CAUGHT', 'DRILL_FAILED', 'CLOSED')),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Manager approvals: single use, bound to one request, signed on the approver's own device.
CREATE TABLE agent.approvals (
    approval_id     TEXT PRIMARY KEY,
    dispute_id      TEXT NOT NULL,
    invoice_id      TEXT NOT NULL REFERENCES agent.invoices(invoice_id),
    request_id      TEXT NOT NULL,
    amount_cents    INT NOT NULL CHECK (amount_cents > 0),
    approver_id     TEXT NOT NULL REFERENCES agent.approver_keys(approver_id),
    initiator_id    TEXT NOT NULL,
    expires_epoch   BIGINT NOT NULL,
    signature_hex   TEXT NOT NULL DEFAULT '',
    webauthn_json   TEXT,
    sign_count      BIGINT NOT NULL DEFAULT 0,
    used_at         TIMESTAMPTZ
);

-- Idea 8: double-entry ledger with holds. A refund first holds money (PENDING), then the hold is POSTED when
-- the bank pays or VOIDED when it refuses for good. A refund the bank reverses later becomes REVERSED.
-- The trigger keeps holds plus payments on an invoice at or below what was paid, whatever the app does.
CREATE TABLE agent.ledger_accounts (
    account_id   TEXT PRIMARY KEY,
    limit_cents  BIGINT NOT NULL CHECK (limit_cents >= 0)
);
CREATE TABLE agent.ledger_transfers (
    transfer_id      UUID PRIMARY KEY,
    debit_account    TEXT NOT NULL REFERENCES agent.ledger_accounts(account_id),
    credit_account   TEXT NOT NULL,
    amount_cents     BIGINT NOT NULL CHECK (amount_cents > 0),
    state            TEXT NOT NULL CHECK (state IN ('PENDING', 'POSTED', 'VOIDED', 'REVERSED')),
    source           TEXT NOT NULL CHECK (source IN ('agent', 'bank_rdr', 'bank_chargeback', 'bulk')),
    ref              TEXT NOT NULL UNIQUE,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at      TIMESTAMPTZ
);
CREATE INDEX idx_ledger_debit ON agent.ledger_transfers (debit_account) WHERE state IN ('PENDING', 'POSTED');

CREATE OR REPLACE FUNCTION agent.ledger_must_not_exceed_limit() RETURNS trigger AS $$
DECLARE
    used BIGINT;
    lim  BIGINT;
BEGIN
    SELECT limit_cents INTO lim FROM agent.ledger_accounts WHERE account_id = NEW.debit_account FOR UPDATE;
    SELECT COALESCE(SUM(amount_cents), 0) INTO used FROM agent.ledger_transfers
     WHERE debit_account = NEW.debit_account AND state IN ('PENDING', 'POSTED');
    IF used > lim THEN
        RAISE EXCEPTION 'ledger limit exceeded on %: % > %', NEW.debit_account, used, lim;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, agent;
-- SECURITY DEFINER: the check locks the account row with its owner's rights; the app itself may not change limits.
REVOKE ALL ON FUNCTION agent.ledger_must_not_exceed_limit() FROM PUBLIC;

CREATE CONSTRAINT TRIGGER trg_ledger_limit
    AFTER INSERT OR UPDATE ON agent.ledger_transfers
    DEFERRABLE INITIALLY IMMEDIATE
    FOR EACH ROW EXECUTE FUNCTION agent.ledger_must_not_exceed_limit();

-- Leased, fenced, backoff-aware Transactional Outbox. One row per request.
-- NEEDS_HUMAN: the billing service may or may not have paid; a person must look before anything else happens.
-- REVERSED (v6): the bank paid, then the refund bounced (a closed card, say); a person must pay another way.
CREATE TABLE agent.refund_outbox (
    id                    UUID PRIMARY KEY,
    idempotency_key       TEXT UNIQUE NOT NULL,
    request_id            TEXT NOT NULL,
    dispute_id            TEXT NOT NULL,
    invoice_id            TEXT NOT NULL REFERENCES agent.invoices(invoice_id),
    user_id               TEXT NOT NULL,
    agent_id              TEXT NOT NULL,
    amount_cents          INT NOT NULL CHECK (amount_cents > 0),
    approval_id           TEXT REFERENCES agent.approvals(approval_id),
    second_approval_id    TEXT REFERENCES agent.approvals(approval_id),
    bulk_mandate_id       TEXT,
    ledger_transfer_id    UUID,
    slip_json             TEXT,
    slip_signature_hex    TEXT,
    slip_pq_signature_hex TEXT,
    status                TEXT NOT NULL CHECK (
                            status IN ('PENDING', 'DISPATCHING', 'RECONCILING', 'BANK_PENDING', 'COMMITTED',
                                       'FAILED_TERMINAL', 'NEEDS_HUMAN', 'REVERSED')
                          ),
    remote_refund_id      TEXT,
    lease_owner           TEXT,
    lease_expires_at      TIMESTAMPTZ,
    next_attempt_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    fence_version         BIGINT NOT NULL DEFAULT 0,
    attempts              INT NOT NULL DEFAULT 0,
    max_attempts          INT NOT NULL DEFAULT 5,
    last_error            TEXT,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_outbox_claimable
    ON agent.refund_outbox (status, next_attempt_at, lease_expires_at, updated_at);
CREATE INDEX idx_outbox_invoice_sum
    ON agent.refund_outbox (invoice_id) WHERE status <> 'FAILED_TERMINAL';

-- Idea 2: the person queue. A refund the AI or the gate does not pay is never dropped silently.
CREATE TABLE agent.review_queue (
    item_id             UUID PRIMARY KEY,
    ticket_id           TEXT,
    dispute_id          TEXT NOT NULL,
    invoice_id          TEXT,
    customer_ref        TEXT NOT NULL,
    reason              TEXT NOT NULL,
    facts_json          TEXT NOT NULL,
    ai_suggestion_json  TEXT,
    priority            INT NOT NULL DEFAULT 0,
    status              TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'RESOLVED', 'HELD_BY_FLOOD_GUARD')),
    resolution          TEXT,
    resolved_by         TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at         TIMESTAMPTZ
);
CREATE INDEX idx_review_customer_day ON agent.review_queue (customer_ref, created_at);

-- Idea 30: appeals and the overturn rate
CREATE TABLE agent.appeals (
    appeal_id         UUID PRIMARY KEY,
    ticket_id         TEXT NOT NULL,
    original_outcome  TEXT NOT NULL,
    final_outcome     TEXT,
    overturned        BOOLEAN,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at       TIMESTAMPTZ
);

-- Ideas 7 and 26: what the bank told us. Events are kept once (duplicates are dropped) and in order per object.
CREATE TABLE agent.bank_events_seen (
    event_id     TEXT PRIMARY KEY,
    object_id    TEXT NOT NULL,
    object_seq   BIGINT NOT NULL,
    event_type   TEXT NOT NULL,
    received_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE agent.bank_object_state (
    object_id  TEXT PRIMARY KEY,
    last_seq   BIGINT NOT NULL,
    state      TEXT NOT NULL
);
-- Scheduled jobs (ops/scheduler.py): when each last ran, so two schedulers never run the same job twice
CREATE TABLE agent.job_runs (
    job            TEXT PRIMARY KEY,
    last_finished  TIMESTAMPTZ,
    last_ok        BOOLEAN,
    last_result    TEXT NOT NULL DEFAULT '',
    runs           INT NOT NULL DEFAULT 0,
    failures       INT NOT NULL DEFAULT 0
);

-- Idea 19: known-answer test tickets sent through the live agent every day, and how it scored
CREATE TABLE agent.mystery_shoppers (
    ticket_id        TEXT PRIMARY KEY,
    run_on           DATE NOT NULL,
    kind             TEXT NOT NULL,
    owed_cents       INT NOT NULL,
    would_pay_cents  INT NOT NULL,
    scored_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Ideas 2 and 20: one fixed question to the customer per case, and its answer
CREATE TABLE agent.customer_questions (
    question_id   TEXT PRIMARY KEY,
    ticket_id     TEXT NOT NULL,
    dispute_id    TEXT NOT NULL UNIQUE,  -- at most one question per case
    kind          TEXT NOT NULL CHECK (kind IN ('which_amount', 'fresh_photo')),
    options_cents INT[],
    nonce         TEXT,
    asked_at      TIMESTAMPTZ NOT NULL,
    expires_at    TIMESTAMPTZ NOT NULL,
    answered_at   TIMESTAMPTZ,
    verdict       TEXT CHECK (verdict IN ('chose_amount', 'unclear', 'photo_ok', 'photo_failed', 'expired')),
    chosen_cents  INT,
    why           TEXT NOT NULL DEFAULT ''
);

-- Idea 32: the switch that unplugs the AI (drills and real incidents), and the record of every drill
CREATE TABLE agent.runtime_flags (
    flag        TEXT PRIMARY KEY,
    until       TIMESTAMPTZ NOT NULL,
    reason      TEXT NOT NULL,
    set_by      TEXT NOT NULL DEFAULT current_user,
    set_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE agent.drills (
    drill_id    TEXT PRIMARY KEY,
    kind        TEXT NOT NULL CHECK (kind IN ('drill', 'incident')),
    started_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    until       TIMESTAMPTZ NOT NULL,
    ended_at    TIMESTAMPTZ,
    reason      TEXT NOT NULL,
    started_by  TEXT NOT NULL DEFAULT current_user
);

-- Idea 28: many customers writing the same complaint means something is broken; engineering hears about it
CREATE TABLE agent.engineering_alerts (
    alert_id      TEXT PRIMARY KEY,
    ticket_ids    TEXT[] NOT NULL,
    size          INT NOT NULL CHECK (size > 0),
    common_words  TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'ACKNOWLEDGED', 'CLOSED')),
    notified      TEXT NOT NULL DEFAULT 'no_webhook' CHECK (notified IN ('no_webhook', 'sent', 'failed')),
    first_seen    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE agent.bank_disputes (
    dispute_ref   TEXT PRIMARY KEY,
    invoice_id    TEXT NOT NULL,
    amount_cents  INT NOT NULL,
    reason_code   TEXT NOT NULL,
    state         TEXT NOT NULL CHECK (state IN ('OPEN', 'RDR_REFUNDED', 'WON', 'LOST', 'CLOSED')),
    evidence_json TEXT,  -- idea 27: the CE 3.0 packet gathered when a card-absent fraud dispute arrived
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE agent.reconciliation_runs (
    run_id       UUID PRIMARY KEY,
    ran_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    report_json  TEXT NOT NULL
);

-- Idea 28: incidents and bulk mandates signed once by a manager
CREATE TABLE agent.bulk_mandates (
    mandate_id      TEXT PRIMARY KEY,
    incident_id     TEXT NOT NULL,
    invoice_ids     TEXT[] NOT NULL,
    amount_cents    INT NOT NULL CHECK (amount_cents > 0),
    approver_id     TEXT NOT NULL REFERENCES agent.approver_keys(approver_id),
    expires_epoch   BIGINT NOT NULL,
    signature_hex   TEXT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE agent.bulk_mandate_uses (
    mandate_id  TEXT NOT NULL REFERENCES agent.bulk_mandates(mandate_id),
    invoice_id  TEXT NOT NULL,
    used_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (mandate_id, invoice_id)
);

-- Idea 22 and 37: customers' public keys, for signed refund mandates sent by their AI assistants
CREATE TABLE agent.customer_keys (
    customer_ref    TEXT PRIMARY KEY,
    public_key_hex  TEXT NOT NULL CHECK (length(public_key_hex) = 64),
    registered_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE agent.mandates_used (
    mandate_id  TEXT PRIMARY KEY,
    used_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Idea 19: lessons from managers' corrections (structured summaries, never raw ticket text). A new lesson is
-- on trial: it reaches the AI only after it beats the current prompt on secret test tickets, and only the
-- model-risk role can switch it on (the agent's app can write a lesson, but not its status).
CREATE TABLE agent.lessons (
    lesson_id   UUID PRIMARY KEY,
    category    TEXT NOT NULL,
    summary     TEXT NOT NULL,
    source      TEXT NOT NULL CHECK (source IN ('manager', 'teacher')),
    status      TEXT NOT NULL DEFAULT 'on_trial' CHECK (status IN ('on_trial', 'in_use', 'turned_down')),
    trial_json  TEXT,
    decided_at  TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Every finished case: ids, amounts and codes only, never ticket text. Used to replay a day with a candidate
-- model (ops/replay.py) and by the control room (ops/control_room.py).
CREATE TABLE agent.decisions (
    decision_id     BIGSERIAL PRIMARY KEY,
    ticket_id       TEXT,
    dispute_id      TEXT NOT NULL,
    invoice_id      TEXT NOT NULL,
    mode            TEXT NOT NULL,
    model           TEXT,
    prompt_version  TEXT,
    choice_key      TEXT,
    amount_cents    INT NOT NULL DEFAULT 0,
    route           TEXT NOT NULL CHECK (route IN ('paid', 'manager', 'person')),
    decision        TEXT NOT NULL,
    reason          TEXT,
    invoice_json    TEXT,
    outbox_id       UUID,
    decided_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_decisions_day ON agent.decisions (decided_at);

-- Shadow mode: what the agent would have paid, beside what people paid
CREATE TABLE agent.shadow_decisions (
    ticket_id          TEXT PRIMARY KEY,
    would_pay_cents    INT NOT NULL,
    decided_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    human_paid_cents   INT
);

-- Idea 20: photo fingerprints, to spot the same picture sent for different claims
CREATE TABLE agent.photo_hashes (
    photo_id      TEXT PRIMARY KEY,
    ticket_id     TEXT NOT NULL,
    customer_ref  TEXT NOT NULL,
    phash_hex     TEXT NOT NULL,
    provenance    TEXT NOT NULL,
    flagged       BOOLEAN NOT NULL DEFAULT false,  -- reused or edited: the agent will not decide on its own
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Idea 24: rule sets, active only once a person has signed them
CREATE TABLE agent.rule_sets (
    version        INT PRIMARY KEY,
    rules_json     TEXT NOT NULL,
    approved_by    TEXT NOT NULL,
    signature_hex  TEXT NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Idea 11: billing-error notices for the card-company version (Regulation Z clocks)
CREATE TABLE agent.billing_error_notices (
    notice_id        TEXT PRIMARY KEY,
    account_ref      TEXT NOT NULL,
    received_on      DATE NOT NULL,
    statement_sent_on DATE NOT NULL,
    cycle_close_days INT[] NOT NULL,
    amount_cents     INT NOT NULL,
    acknowledged_on  DATE,
    resolved_on      DATE
);

-- Idea 11: Regulation Z deadlines that are near or missed, each raised once
CREATE TABLE agent.regz_alarms (
    notice_id  TEXT NOT NULL REFERENCES agent.billing_error_notices(notice_id),
    kind       TEXT NOT NULL CHECK (kind IN ('acknowledge_soon', 'acknowledge_late', 'resolve_soon', 'resolve_late')),
    due_on     DATE NOT NULL,
    raised_on  DATE NOT NULL,
    PRIMARY KEY (notice_id, kind)
);

-- Per-dispute audit ledger. The app may only add rows, and triggers refuse changes even from the owner.
-- That is append-only, not tamper-proof: an owner can switch a trigger off. Hash links and signatures reveal
-- a changed or forged entry; a checkpoint co-signed by an outside witness (idea 6) reveals deleted ones.
-- v6: each entry carries a second, quantum-safe ML-DSA signature (idea 33).
CREATE TABLE agent.audit_ledger (
    seq_id            BIGSERIAL PRIMARY KEY,
    stream_id         TEXT NOT NULL,
    stream_seq        BIGINT NOT NULL CHECK (stream_seq >= 1),
    event_type        TEXT NOT NULL,
    payload_json      TEXT NOT NULL,
    prev_hash         TEXT NOT NULL,
    entry_hash        TEXT NOT NULL UNIQUE,
    signature_hex     TEXT NOT NULL,
    pq_signature_hex  TEXT NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (stream_id, stream_seq)
);
CREATE INDEX idx_audit_stream ON agent.audit_ledger (stream_id, stream_seq DESC);

CREATE OR REPLACE FUNCTION agent.forbid_audit_mutation() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'agent.audit_ledger is append-only: rows cannot be changed or removed';
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_audit_ledger_worm_row
    BEFORE UPDATE OR DELETE ON agent.audit_ledger
    FOR EACH ROW EXECUTE FUNCTION agent.forbid_audit_mutation();

CREATE TRIGGER trg_audit_ledger_worm_truncate
    BEFORE TRUNCATE ON agent.audit_ledger
    FOR EACH STATEMENT EXECUTE FUNCTION agent.forbid_audit_mutation();

-- Idea 6: checkpoints of the whole log (a Merkle tree head) and the outside witness's co-signature
CREATE TABLE agent.audit_checkpoints (
    tree_size         BIGINT PRIMARY KEY,
    root_hash_hex     TEXT NOT NULL,
    checkpoint_text   TEXT NOT NULL,
    witness_cosig     TEXT NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Remote billing service (the bank stand-in), isolated from aegis_app
CREATE TABLE billing.refund_fences (
    idempotency_key  TEXT PRIMARY KEY,
    max_fence_token  BIGINT NOT NULL DEFAULT 0
);

-- Idea 7 and 27: the original card charges. A refund can only go back to a charge, and never above it.
CREATE TABLE billing.charges (
    charge_id         TEXT PRIMARY KEY,
    invoice_id        TEXT NOT NULL UNIQUE,
    dispute_id        TEXT NOT NULL,
    amount_cents      INT NOT NULL CHECK (amount_cents > 0),
    card_fingerprint  TEXT NOT NULL DEFAULT 'card-unknown',
    ip_address        TEXT,
    device_id         TEXT,
    account_ref       TEXT,
    settled_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    disputed          BOOLEAN NOT NULL DEFAULT false,
    fraud_reported    BOOLEAN NOT NULL DEFAULT false,
    card_closed       BOOLEAN NOT NULL DEFAULT false
);

CREATE TABLE billing.refunds (
    remote_refund_id     TEXT PRIMARY KEY,
    idempotency_key      TEXT UNIQUE NOT NULL,
    request_fingerprint  TEXT NOT NULL,
    dispute_id           TEXT NOT NULL,
    invoice_id           TEXT NOT NULL,
    amount_cents         INT NOT NULL CHECK (amount_cents > 0),
    fence_token          BIGINT NOT NULL,
    state                TEXT NOT NULL DEFAULT 'succeeded' CHECK (state IN ('pending', 'succeeded', 'failed')),
    failure_reason       TEXT,
    channel              TEXT NOT NULL DEFAULT 'api' CHECK (channel IN ('api', 'rdr', 'chargeback')),
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE billing.request_telemetry (
    id               BIGSERIAL PRIMARY KEY,
    idempotency_key  TEXT NOT NULL,
    http_method      TEXT NOT NULL CHECK (http_method IN ('GET', 'POST')),
    status_code      INT NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_telemetry_key ON billing.request_telemetry (idempotency_key, http_method);

-- Ideas 7 and 26: the bank's event feed (refund outcomes, disputes), read by the agent in order
CREATE TABLE billing.events (
    seq           BIGSERIAL PRIMARY KEY,
    event_id      TEXT UNIQUE NOT NULL,
    event_type    TEXT NOT NULL,
    object_id     TEXT NOT NULL,
    object_seq    BIGINT NOT NULL,
    payload_json  TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE billing.disputes (
    dispute_ref   TEXT PRIMARY KEY,
    charge_id     TEXT NOT NULL REFERENCES billing.charges(charge_id),
    reason_code   TEXT NOT NULL,
    amount_cents  INT NOT NULL CHECK (amount_cents > 0),
    state         TEXT NOT NULL CHECK (state IN ('OPEN', 'RDR_REFUNDED', 'WON', 'LOST')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Idea 26: the merchant's pre-dispute rules (Rapid Dispute Resolution style)
CREATE TABLE billing.rdr_rules (
    rule_id            TEXT PRIMARY KEY,
    max_amount_cents   INT NOT NULL,
    reason_codes       TEXT[] NOT NULL
);

-- Idea 12: the vault's own records. Only vault_app can touch them, not the agent's app.
CREATE TABLE vault.issued_slips (
    slip_id          TEXT PRIMARY KEY,
    idempotency_key  TEXT NOT NULL UNIQUE,
    dispute_id       TEXT NOT NULL,
    invoice_id       TEXT NOT NULL,
    amount_cents     INT NOT NULL CHECK (amount_cents > 0),
    autonomous       BOOLEAN NOT NULL,
    approval_ids     TEXT[] NOT NULL DEFAULT '{}',
    bulk_mandate_id  TEXT,
    slip_b64         TEXT NOT NULL,
    sig_hex          TEXT NOT NULL,
    pq_sig_hex       TEXT NOT NULL,
    issued_at        TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX idx_vault_autonomous ON vault.issued_slips (issued_at) WHERE autonomous;
CREATE TABLE vault.used_approvals (
    approval_id  TEXT PRIMARY KEY,
    slip_id      TEXT NOT NULL
);
CREATE TABLE vault.used_bulk (
    mandate_id  TEXT NOT NULL,
    invoice_id  TEXT NOT NULL,
    slip_id     TEXT NOT NULL,
    PRIMARY KEY (mandate_id, invoice_id)
);

-- Strict least-privilege grants
REVOKE ALL ON SCHEMA agent, billing, vault FROM PUBLIC;

GRANT USAGE ON SCHEMA agent TO aegis_app;
GRANT SELECT, INSERT, UPDATE ON
    agent.invoices,
    agent.documents,
    agent.velocity_buckets,
    agent.approvals,
    agent.refund_outbox,
    agent.approval_requests,
    agent.review_queue,
    agent.appeals,
    agent.ledger_transfers,
    agent.bank_object_state,
    agent.bank_disputes,
    agent.shadow_decisions,
    agent.brakes
TO aegis_app;
GRANT SELECT, INSERT ON
    agent.tickets, agent.audit_ledger, agent.ledger_accounts, agent.subject_keys,
    agent.bank_events_seen, agent.reconciliation_runs, agent.bulk_mandate_uses, agent.mandates_used,
    agent.photo_hashes, agent.audit_checkpoints, agent.bulk_mandates, agent.decisions
TO aegis_app;
GRANT SELECT ON agent.lessons TO aegis_app;
GRANT SELECT, INSERT, UPDATE ON agent.engineering_alerts, agent.job_runs TO aegis_app;
GRANT SELECT, INSERT ON agent.mystery_shoppers, agent.regz_alarms TO aegis_app;
GRANT SELECT, INSERT, UPDATE ON agent.customer_questions TO aegis_app;
GRANT SELECT ON agent.runtime_flags, agent.drills TO aegis_app;  -- the agent reads the switch, never turns it
GRANT INSERT (lesson_id, category, summary, source) ON agent.lessons TO aegis_app;
GRANT SELECT ON
    agent.approver_keys, agent.customer_keys, agent.rule_sets, agent.billing_error_notices
TO aegis_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA agent TO aegis_app;

-- Idea 31: only the privacy officer can forget a customer
GRANT USAGE ON SCHEMA agent TO privacy_officer;
GRANT SELECT, DELETE ON agent.subject_keys TO privacy_officer;

-- Idea 19: only model risk can switch a lesson on or turn it down, after a trial on secret test tickets
GRANT USAGE ON SCHEMA agent TO model_risk;
GRANT SELECT ON agent.lessons TO model_risk;
GRANT UPDATE (status, trial_json, decided_at) ON agent.lessons TO model_risk;

-- Idea 32: only model risk can unplug the AI and plug it back in, and read what happened meanwhile
GRANT SELECT, INSERT, UPDATE ON agent.runtime_flags, agent.drills TO model_risk;
GRANT SELECT ON agent.decisions TO model_risk;

-- Idea 24: model risk records a rule set a manager signed; the gate checks the signature again when it reads it
GRANT SELECT, INSERT ON agent.rule_sets TO model_risk;
GRANT SELECT ON agent.approver_keys TO model_risk;

GRANT USAGE ON SCHEMA billing TO billing_app;
GRANT SELECT, INSERT, UPDATE ON
    billing.refund_fences,
    billing.refunds,
    billing.request_telemetry,
    billing.charges,
    billing.events,
    billing.disputes
TO billing_app;
GRANT SELECT ON billing.rdr_rules TO billing_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA billing TO billing_app;

GRANT USAGE ON SCHEMA vault TO vault_app;
GRANT SELECT, INSERT ON vault.issued_slips, vault.used_approvals, vault.used_bulk TO vault_app;
GRANT USAGE ON SCHEMA agent TO vault_app;
GRANT SELECT ON agent.approver_keys, agent.approvals, agent.bulk_mandates TO vault_app;
