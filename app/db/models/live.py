"""PostgreSQL records for the live-trial foundation (L1 work in progress)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PostgreSQLUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class LiveRuntimeControl(Base):
    __tablename__ = "live_runtime_control"
    __table_args__ = (
        CheckConstraint("id = 'primary'", name="ck_live_control_singleton"),
        CheckConstraint("fence >= 0", name="ck_live_control_fence"),
        CheckConstraint("revision >= 0", name="ck_live_control_revision"),
    )

    id: Mapped[str] = mapped_column(String(20), primary_key=True)
    fence: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    owner_uuid: Mapped[UUID | None] = mapped_column(PostgreSQLUUID(as_uuid=True))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    stop_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class LiveStream(Base):
    __tablename__ = "live_streams"
    __table_args__ = (
        CheckConstraint("provider = 'upstox'", name="ck_live_stream_provider"),
        UniqueConstraint("id", "runtime_epoch", name="uq_live_stream_epoch"),
    )

    id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4)
    provider: Mapped[str] = mapped_column(String(30), nullable=False)
    runtime_epoch: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decoder_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    config_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    metadata_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    gap_summary: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class LiveInstrumentSnapshot(Base):
    __tablename__ = "live_instrument_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "provider_key", "snapshot_date", "content_hash", name="uq_live_instrument_snapshot"
        ),
        CheckConstraint(
            "tick_size > 0 AND tick_size <> CAST('NaN' AS NUMERIC)", name="ck_live_instrument_tick"
        ),
        CheckConstraint("lot_size > 0", name="ck_live_instrument_lot"),
        CheckConstraint(
            "(tick_size IS NOT NULL AND lot_size IS NOT NULL) OR "
            "(instrument_type = 'INDEX' AND tick_size IS NULL AND lot_size IS NULL AND expiry IS NULL)",
            name="ck_live_instrument_execution_units",
        ),
    )

    id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4)
    provider_key: Mapped[str] = mapped_column(String(250), nullable=False)
    snapshot_date: Mapped[date] = mapped_column(Date, nullable=False)
    raw_metadata: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    segment: Mapped[str] = mapped_column(String(80), nullable=False)
    instrument_type: Mapped[str] = mapped_column(String(80), nullable=False)
    expiry: Mapped[date | None] = mapped_column(Date)
    tick_size: Mapped[Decimal | None] = mapped_column(Numeric(28, 10))
    lot_size: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class LivePolicy(Base):
    __tablename__ = "live_policies"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('PAPER', 'FEATURE', 'INSTRUMENT_MANIFEST', 'CALENDAR')",
            name="ck_live_policy_kind",
        ),
        UniqueConstraint("body_hash", name="uq_live_policy_hash"),
    )

    id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    version: Mapped[str] = mapped_column(String(100), nullable=False)
    body: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    body_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    fixture_only: Mapped[bool] = mapped_column(Boolean, nullable=False)
    approval_identity: Mapped[str | None] = mapped_column(String(250))
    approval_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approval_source: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class LiveInputEvent(Base):
    __tablename__ = "live_input_events"
    __table_args__ = (
        CheckConstraint(
            "sequence > 0 AND connection_generation >= 0 AND ingress_monotonic_ns >= 0",
            name="ck_live_input_counters",
        ),
        CheckConstraint("available_at >= received_at", name="ck_live_input_availability"),
        CheckConstraint(
            "system_event_key IS NULL OR origin IN ('SYSTEM', 'OPERATOR')",
            name="ck_live_input_system_key",
        ),
        CheckConstraint("schema_version = 'stockbot.live-input.v1'", name="ck_live_input_schema"),
        CheckConstraint(
            "kind IN ('QUOTE_PATCH', 'MARKET_STATUS', 'TIMER', 'BAR_FINAL', 'WARMUP', 'GAP', 'METADATA', 'COMMAND_BARRIER', 'INTENT_ACTIVATION')",
            name="ck_live_input_kind",
        ),
        CheckConstraint(
            "origin IN ('WS_UPDATE', 'WS_INITIAL_SNAPSHOT', 'REST_SNAPSHOT', 'REST_HISTORY', 'SYSTEM', 'OPERATOR')",
            name="ck_live_input_origin",
        ),
        UniqueConstraint("system_event_key", name="uq_live_input_system_event_key"),
        UniqueConstraint("stream_id", "sequence", name="uq_live_input_stream_sequence"),
        ForeignKeyConstraint(
            ["stream_id", "runtime_epoch"],
            ["live_streams.id", "live_streams.runtime_epoch"],
            ondelete="RESTRICT",
            name="fk_live_input_stream_epoch",
        ),
    )

    sequence: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    stream_id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), nullable=False)
    runtime_epoch: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(40), nullable=False)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    instrument_key: Mapped[str | None] = mapped_column(String(250))
    source_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ingress_monotonic_ns: Mapped[int] = mapped_column(BigInteger, nullable=False)
    connection_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    origin: Mapped[str] = mapped_column(String(40), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    quality: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    system_event_key: Mapped[str | None] = mapped_column(String(250))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class LiveTrialSession(Base):
    __tablename__ = "live_trial_sessions"
    __table_args__ = (
        CheckConstraint("mode IN ('SHADOW', 'PAPER')", name="ck_live_session_mode"),
        CheckConstraint(
            "mode != 'PAPER' OR paper_policy_id IS NOT NULL", name="ck_live_session_paper_policy"
        ),
        CheckConstraint(
            "state IN ('CREATED', 'STARTING', 'WARMING', 'RUNNING', 'PAUSED', 'STOPPING', 'STOPPED', 'FAILED')",
            name="ck_live_session_state",
        ),
        CheckConstraint("revision >= 0 AND cursor >= 0", name="ck_live_session_counters"),
        Index("ix_live_session_state_created", "state", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4)
    mode: Mapped[str] = mapped_column(String(20), nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    algorithm_version_id: Mapped[UUID] = mapped_column(
        ForeignKey("algorithm_versions.id", ondelete="RESTRICT"), nullable=False
    )
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    definition_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    current_stream_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("live_streams.id", ondelete="RESTRICT")
    )
    paper_policy_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("live_policies.id", ondelete="RESTRICT")
    )
    starting_capital: Mapped[Decimal | None] = mapped_column(Numeric(28, 10))
    cursor: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    checkpoint: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    checkpoint_version: Mapped[str] = mapped_column(String(80), nullable=False)
    checkpoint_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class LiveSessionStream(Base):
    """Bindings retain prior streams when a session explicitly resumes."""

    __tablename__ = "live_session_streams"
    session_id: Mapped[UUID] = mapped_column(
        ForeignKey("live_trial_sessions.id", ondelete="RESTRICT"), primary_key=True
    )
    stream_id: Mapped[UUID] = mapped_column(
        ForeignKey("live_streams.id", ondelete="RESTRICT"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class LivePolicyInstrument(Base):
    __tablename__ = "live_policy_instruments"
    policy_id: Mapped[UUID] = mapped_column(
        ForeignKey("live_policies.id", ondelete="RESTRICT"), primary_key=True
    )
    instrument_snapshot_id: Mapped[UUID] = mapped_column(
        ForeignKey("live_instrument_snapshots.id", ondelete="RESTRICT"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class LiveTrialCommand(Base):
    __tablename__ = "live_trial_commands"
    __table_args__ = (
        UniqueConstraint("principal", "idempotency_key", name="uq_live_command_principal_key"),
        UniqueConstraint("session_id", "id", name="uq_live_command_session_id"),
        CheckConstraint(
            "status IN ('PENDING', 'APPLIED', 'REJECTED')", name="ck_live_command_status"
        ),
        CheckConstraint("expected_revision >= 0", name="ck_live_command_revision"),
        Index("ix_live_command_status_accepted", "status", "accepted_at"),
    )
    id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4)
    session_id: Mapped[UUID] = mapped_column(
        ForeignKey("live_trial_sessions.id", ondelete="RESTRICT"), nullable=False
    )
    command: Mapped[str] = mapped_column(String(40), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(250), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    request_body: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    expected_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    principal: Mapped[str] = mapped_column(String(250), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    barrier_sequence: Mapped[int | None] = mapped_column(
        ForeignKey("live_input_events.sequence", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class LiveDecision(Base):
    __tablename__ = "live_decisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["stream_id", "source_sequence"],
            ["live_input_events.stream_id", "live_input_events.sequence"],
            ondelete="RESTRICT",
            name="fk_live_decision_input",
        ),
        ForeignKeyConstraint(
            ["session_id", "stream_id"],
            ["live_session_streams.session_id", "live_session_streams.stream_id"],
            ondelete="RESTRICT",
            name="fk_live_decision_session_stream",
        ),
        UniqueConstraint(
            "session_id", "source_sequence", "ordinal", name="uq_live_decision_source_ordinal"
        ),
        CheckConstraint(
            "ordinal >= 0 AND origin = 'FORWARD'", name="ck_live_decision_origin_ordinal"
        ),
        UniqueConstraint("session_id", "id", name="uq_live_decision_session_id"),
    )
    id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4)
    session_id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), nullable=False)
    stream_id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), nullable=False)
    source_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    decision_type: Mapped[str] = mapped_column(String(80), nullable=False)
    reason_codes: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    input_references: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    feature_references: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    outputs: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    code_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    policy_digest: Mapped[str | None] = mapped_column(String(64))
    origin: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class LiveTrialEvent(Base):
    __tablename__ = "live_trial_events"
    __table_args__ = (
        UniqueConstraint("session_id", "sequence", name="uq_live_trial_event_sequence"),
        ForeignKeyConstraint(
            ["session_id", "decision_id"],
            ["live_decisions.session_id", "live_decisions.id"],
            ondelete="RESTRICT",
            name="fk_live_trial_event_decision",
        ),
        ForeignKeyConstraint(
            ["session_id", "command_id"],
            ["live_trial_commands.session_id", "live_trial_commands.id"],
            ondelete="RESTRICT",
            name="fk_live_trial_event_command",
        ),
        CheckConstraint("sequence > 0", name="ck_live_trial_event_sequence"),
    )
    id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4)
    session_id: Mapped[UUID] = mapped_column(
        ForeignKey("live_trial_sessions.id", ondelete="RESTRICT"), nullable=False
    )
    sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    version: Mapped[str] = mapped_column(String(80), nullable=False)
    decision_id: Mapped[UUID | None] = mapped_column(PostgreSQLUUID(as_uuid=True))
    command_id: Mapped[UUID | None] = mapped_column(PostgreSQLUUID(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class LiveQualityInterval(Base):
    __tablename__ = "live_quality_intervals"
    __table_args__ = (
        ForeignKeyConstraint(
            ["session_id", "stream_id"],
            ["live_session_streams.session_id", "live_session_streams.stream_id"],
            ondelete="RESTRICT",
            name="fk_live_quality_session_stream",
        ),
        ForeignKeyConstraint(
            ["stream_id", "start_sequence"],
            ["live_input_events.stream_id", "live_input_events.sequence"],
            ondelete="RESTRICT",
            name="fk_live_quality_start",
        ),
        ForeignKeyConstraint(
            ["stream_id", "end_sequence"],
            ["live_input_events.stream_id", "live_input_events.sequence"],
            ondelete="RESTRICT",
            name="fk_live_quality_end",
        ),
        CheckConstraint(
            "end_sequence IS NULL OR end_sequence >= start_sequence",
            name="ck_live_quality_sequence_order",
        ),
        CheckConstraint(
            "ended_at IS NULL OR ended_at >= started_at", name="ck_live_quality_time_order"
        ),
    )
    id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4)
    stream_id: Mapped[UUID] = mapped_column(
        ForeignKey("live_streams.id", ondelete="RESTRICT"), nullable=False
    )
    session_id: Mapped[UUID | None] = mapped_column(PostgreSQLUUID(as_uuid=True))
    instrument_key: Mapped[str | None] = mapped_column(String(250))
    start_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    end_sequence: Mapped[int | None] = mapped_column(BigInteger)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cause: Mapped[str] = mapped_column(String(100), nullable=False)
    continuity_impact: Mapped[str] = mapped_column(Text, nullable=False)
    resolution: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    acknowledgement: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
