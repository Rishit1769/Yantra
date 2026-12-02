"""Immutable effect-journal tables for the main SQLite migration ledger.

Provenance
----------
These statements are a byte-for-byte copy of the committed effect-journal DDL
in ``yantra.storage.effect_sql`` (``_EFFECT_DDL`` through
``_BATCH_CONTINUATION_DDL``, ``EFFECT_JOURNAL_SCHEMA_VERSION = 6``) at the
committed review baseline used by this unit. They are frozen here on purpose:

* migration 3 records a checksum over exactly this text, so it may never be
  edited after the migration ships;
* the adapter does not import a live, mutable DDL tuple from ``effect_sql`` —
  a later effect-journal feature may extend its own setup statements without
  silently changing what migration 3 already applied;
* the effect-journal transaction module keeps its own idempotent setup helper
  for standalone connections; this module is the durable on-disk source of
  truth for the main storage ledger.

Changing any statement below changes the recorded migration checksum and makes
every existing v3 database fail closed, which is the intended safety property.
"""

from __future__ import annotations

from typing import Final

MIGRATION_3_STATEMENTS: Final[tuple[str, ...]] = (
    """
CREATE TABLE IF NOT EXISTS effect_journal_effect (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    effect_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    account TEXT,
    policy_version TEXT NOT NULL,
    authority_epoch INTEGER NOT NULL CHECK (authority_epoch >= 0),
    effect_class TEXT NOT NULL,
    target_kind TEXT NOT NULL,
    target_identifier TEXT NOT NULL,
    operation TEXT NOT NULL,
    proposal_digest TEXT NOT NULL,
    idempotency_reference TEXT,
    state TEXT NOT NULL,
    current_attempt_sequence INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL CHECK (version >= 0),
    binding_digest TEXT NOT NULL,
    effect_digest TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, effect_id),
    UNIQUE (owner_id, tenant_id, effect_id)
)
    """,
    """
CREATE TABLE IF NOT EXISTS effect_journal_lease (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    holder_id TEXT NOT NULL,
    fence INTEGER NOT NULL CHECK (fence >= 1),
    expires_at TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    authority_epoch INTEGER NOT NULL CHECK (authority_epoch >= 0),
    PRIMARY KEY (owner_id, run_id)
)
    """,
    """
CREATE TABLE IF NOT EXISTS effect_journal_approval (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    approval_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 0),
    state TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    proposal_digest TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    authority_epoch INTEGER NOT NULL CHECK (authority_epoch >= 0),
    effect_id TEXT,
    invocation_id TEXT,
    consumed_at TEXT,
    argument_sha256 TEXT,
    authorization_sha256 TEXT,
    preview_sha256 TEXT,
    approver_principal_id TEXT,
    approver_tenant_id TEXT,
    approver_instance_id TEXT,
    provisioned_at TEXT,
    PRIMARY KEY (owner_id, approval_id),
    FOREIGN KEY (owner_id, tenant_id, effect_id)
        REFERENCES effect_journal_effect (owner_id, tenant_id, effect_id)
)
    """,
    """
CREATE TABLE IF NOT EXISTS effect_journal_retry_authority (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    effect_id TEXT NOT NULL,
    proposal_digest TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    max_attempts INTEGER NOT NULL CHECK (max_attempts >= 1),
    expires_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, effect_id),
    FOREIGN KEY (owner_id, tenant_id, effect_id)
        REFERENCES effect_journal_effect (owner_id, tenant_id, effect_id)
)
    """,
    """
CREATE TABLE IF NOT EXISTS effect_journal_attempt (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    effect_id TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence >= 1),
    invocation_id TEXT NOT NULL,
    state TEXT NOT NULL,
    claim_id TEXT NOT NULL,
    claim_digest TEXT NOT NULL,
    proposal_digest TEXT NOT NULL,
    claim_issued_at TEXT NOT NULL,
    claim_expires_at TEXT NOT NULL,
    fence_holder_id TEXT NOT NULL,
    fence_token INTEGER NOT NULL CHECK (fence_token >= 1),
    fence_expires_at TEXT NOT NULL,
    approval_id TEXT NOT NULL,
    approval_version INTEGER NOT NULL CHECK (approval_version >= 0),
    authorization_digest TEXT NOT NULL,
    evidence_kind TEXT,
    evidence_digest TEXT,
    recorded_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, effect_id, sequence),
    UNIQUE (owner_id, invocation_id),
    UNIQUE (owner_id, claim_id),
    FOREIGN KEY (owner_id, tenant_id, effect_id)
        REFERENCES effect_journal_effect (owner_id, tenant_id, effect_id)
)
    """,
    """
CREATE TABLE IF NOT EXISTS effect_journal_outbound_intent (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    effect_id TEXT NOT NULL,
    invocation_id TEXT NOT NULL,
    attempt_sequence INTEGER NOT NULL CHECK (attempt_sequence >= 1),
    claim_digest TEXT NOT NULL,
    target_kind TEXT NOT NULL,
    target_identifier TEXT NOT NULL,
    operation TEXT NOT NULL,
    idempotency_reference TEXT,
    intent_digest TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, effect_id, attempt_sequence),
    UNIQUE (owner_id, invocation_id),
    FOREIGN KEY (owner_id, tenant_id, effect_id)
        REFERENCES effect_journal_effect (owner_id, tenant_id, effect_id)
)
    """,
    """
CREATE TABLE IF NOT EXISTS effect_journal_event (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence >= 1),
    effect_id TEXT NOT NULL,
    invocation_id TEXT,
    kind TEXT NOT NULL,
    evidence_digest TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, run_id, sequence),
    FOREIGN KEY (owner_id, tenant_id, effect_id)
        REFERENCES effect_journal_effect (owner_id, tenant_id, effect_id)
)
    """,
    """
CREATE TABLE IF NOT EXISTS effect_journal_settlement (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    effect_id TEXT NOT NULL,
    invocation_id TEXT NOT NULL,
    attempt_sequence INTEGER NOT NULL CHECK (attempt_sequence >= 1),
    claim_digest TEXT NOT NULL,
    outcome TEXT NOT NULL,
    receipt_digest TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    committed_version INTEGER NOT NULL CHECK (committed_version >= 0),
    event_sequence INTEGER NOT NULL CHECK (event_sequence >= 1),
    cursor INTEGER NOT NULL CHECK (cursor >= 0),
    settled_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, effect_id, attempt_sequence),
    UNIQUE (owner_id, invocation_id),
    FOREIGN KEY (owner_id, tenant_id, effect_id)
        REFERENCES effect_journal_effect (owner_id, tenant_id, effect_id)
)
    """,
    """
CREATE TABLE IF NOT EXISTS effect_journal_observation (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    effect_id TEXT NOT NULL,
    attempt_sequence INTEGER NOT NULL CHECK (attempt_sequence >= 1),
    evidence_kind TEXT NOT NULL,
    evidence_digest TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    provider_reference TEXT,
    trusted_executor INTEGER NOT NULL CHECK (trusted_executor IN (0, 1)),
    uncertainty_reason TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, effect_id, attempt_sequence),
    FOREIGN KEY (owner_id, tenant_id, effect_id)
        REFERENCES effect_journal_effect (owner_id, tenant_id, effect_id)
)
    """,
    """
CREATE TABLE IF NOT EXISTS effect_journal_predispatch_evidence (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    effect_id TEXT NOT NULL,
    attempt_sequence INTEGER NOT NULL CHECK (attempt_sequence >= 1),
    claim_digest TEXT NOT NULL,
    evidence_kind TEXT NOT NULL CHECK (evidence_kind = 'pre_dispatch_failed'),
    evidence_digest TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    trusted_executor INTEGER NOT NULL CHECK (trusted_executor = 1),
    request_digest TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, effect_id, attempt_sequence),
    FOREIGN KEY (owner_id, tenant_id, effect_id)
        REFERENCES effect_journal_effect (owner_id, tenant_id, effect_id)
)
    """,
    """
CREATE TABLE IF NOT EXISTS effect_journal_batch_continuation (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    response_digest TEXT NOT NULL,
    proposal_digests TEXT NOT NULL,
    next_position INTEGER NOT NULL CHECK (next_position >= 0),
    pending_approval_id TEXT,
    version INTEGER NOT NULL CHECK (version >= 1),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, run_id)
)
    """,
)
