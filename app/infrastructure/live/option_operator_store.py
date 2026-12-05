"""Durable operator queue and in-app alerts in the existing append-only journal."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session, aliased

from app.db.models.live import LiveTrialEvent, LiveTrialSession
from app.db.models.option_strategy import OptionStrategyInstance
from app.db.repositories.option_strategy import restore_option_strategy
from app.domain.live.option_operator import FlattenCommand
from app.domain.live.values import canonical_hash

VERSION = "stockbot.option-operator.v1"
REQUEST = "OPTION_FLATTEN_REQUESTED"
RESULT = "OPTION_FLATTEN_APPLIED"


def operator_artifact_hash() -> str:
    root = Path(__file__).resolve().parents[2]
    return canonical_hash(
        {
            name: (root / name).read_bytes().hex()
            for name in (
                "domain/live/option_operator.py",
                "domain/live/option_execution.py",
                "application/live/option_execution_checkpoint.py",
                "infrastructure/live/option_execution_store.py",
                "infrastructure/live/option_operator_store.py",
                "infrastructure/live/option_runtime.py",
            )
        }
    )


def append_operator_event(
    session: Session, trial: LiveTrialSession, kind: str, payload: dict[str, Any]
) -> LiveTrialEvent:
    """Caller holds the trial row lock; all writers share its sequence namespace."""
    session.flush()
    sequence = (
        session.scalar(
            select(func.max(LiveTrialEvent.sequence)).where(LiveTrialEvent.session_id == trial.id)
        )
        or 0
    )
    row = LiveTrialEvent(
        session_id=trial.id,
        sequence=sequence + 1,
        event_type=kind,
        version=VERSION,
        payload=payload,
    )
    session.add(row)
    session.flush()
    return row


def pending_flatten(session: Session, trial_id: UUID) -> LiveTrialEvent | None:
    done = aliased(LiveTrialEvent)
    finished = (
        select(done.sequence)
        .where(
            done.session_id == LiveTrialEvent.session_id,
            done.event_type == RESULT,
            done.payload["command_id"].astext == LiveTrialEvent.payload["command_id"].astext,
        )
        .exists()
    )
    return session.scalar(
        select(LiveTrialEvent)
        .where(
            LiveTrialEvent.session_id == trial_id, LiveTrialEvent.event_type == REQUEST, ~finished
        )
        .order_by(LiveTrialEvent.sequence)
        .limit(1)
    )


def pending_flatten_sessions() -> Select[tuple[UUID]]:
    done = aliased(LiveTrialEvent)
    finished = (
        select(done.sequence)
        .where(
            done.session_id == LiveTrialEvent.session_id,
            done.event_type == RESULT,
            done.payload["command_id"].astext == LiveTrialEvent.payload["command_id"].astext,
        )
        .exists()
    )
    return select(LiveTrialEvent.session_id).where(LiveTrialEvent.event_type == REQUEST, ~finished)


def queue_paper_flatten(
    session: Session, trial_id: UUID, command: FlattenCommand, *, now: datetime | None = None
) -> LiveTrialEvent:
    now = now or datetime.now(UTC)
    if now.utcoffset() is None:
        raise ValueError("Operator request time must be aware")
    trial = session.get_one(LiveTrialSession, trial_id, with_for_update=True)
    instance = session.get(OptionStrategyInstance, trial_id)
    if instance is None:
        raise ValueError("Paper flatten requires an expanded strategy session")
    binding, checkpoint = restore_option_strategy(trial, instance)
    if command.principal != binding.scope.owner:
        raise ValueError("Operator principal does not own this strategy")
    previous = session.scalar(
        select(LiveTrialEvent)
        .where(
            LiveTrialEvent.session_id == trial_id,
            LiveTrialEvent.event_type == REQUEST,
            LiveTrialEvent.payload["command"]["idempotency_key"].astext == command.idempotency_key,
        )
        .limit(1)
    )
    if previous is not None:
        original = FlattenCommand.model_validate(previous.payload["command"])
        if previous.payload.get("command_hash") != original.digest or original.model_dump(
            exclude={"expected_revision"}
        ) != command.model_dump(exclude={"expected_revision"}):
            raise ValueError("Idempotency key already identifies another operator request")
        return previous
    if trial.revision != command.expected_revision:
        raise ValueError("Operator request revision is stale")
    if (
        trial.state not in {"RUNNING", "PAUSED"}
        or trial.current_stream_id is None
        or trial.definition.get("algorithm", {}).get("option_execution") is None
    ):
        raise ValueError("Paper flatten requires a running or paused execution account")
    if pending_flatten(session, trial_id) is not None:
        raise ValueError("Another paper-flatten command is awaiting its barrier")
    if checkpoint.available_at is not None and now < checkpoint.available_at:
        raise ValueError("Operator request cannot precede the saved journal cut")
    row = append_operator_event(
        session,
        trial,
        REQUEST,
        {
            "command_id": str(uuid4()),
            "command": command.model_dump(mode="json"),
            "command_hash": command.digest,
            "identity_hash": binding.digest,
            "target_position_id": str(checkpoint.position.id) if checkpoint.position else None,
            "requested_at": now.isoformat(),
        },
    )
    trial.revision += 1
    session.flush()
    return row


ALERT_CODES = {
    "OPTION_FEED_GAP": "WARNING",
    "OPTION_FEED_RECOVERED": "INFO",
    "PAPER_EXIT_DELAY_ALERT": "ERROR",
    "UNRESOLVED_SETTLEMENT_ALERT": "ERROR",
    "OFFICIAL_SETTLEMENT_EVIDENCE_REJECTED": "ERROR",
    "OPERATOR_PAPER_FLATTEN": "WARNING",
    "OPERATOR_PAPER_FLATTEN_CLOSED": "INFO",
    "OPERATOR_PAPER_FLATTEN_SETTLED": "INFO",
    "EXPANDED_STRATEGY_ERROR": "ERROR",
    "OPERATOR_FLATTEN_REJECTED": "ERROR",
    "LOSS_STREAK_RESUMED": "INFO",
}


def record_operator_alerts(
    session: Session,
    trial: LiveTrialSession,
    codes: list[str],
    *,
    source_sequence: int,
    stream: UUID,
) -> None:
    for code in dict.fromkeys(codes):
        if code in ALERT_CODES:
            append_operator_event(
                session,
                trial,
                "OPTION_ALERT",
                {
                    "code": code,
                    "severity": ALERT_CODES[code],
                    "source_sequence": source_sequence,
                    "stream_id": str(stream),
                    "delivery": "DURABLE_IN_APP",
                    "external_delivery": False,
                },
            )
