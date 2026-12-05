"""Transaction-scoped runtime ownership primitives for live trials.

The caller owns commit/rollback. The singleton control row must be seeded by the
L1 migration. All decision and journal transactions must also call the fence check.
"""

import json
from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.application.live.snapshots import validate_policy_snapshot
from app.db.models.live import (
    LiveDecision,
    LiveInputEvent,
    LiveInstrumentSnapshot,
    LivePolicy,
    LivePolicyInstrument,
    LiveRuntimeControl,
    LiveSessionStream,
    LiveTrialCommand,
    LiveTrialEvent,
    LiveTrialSession,
)
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.policies import PolicyKind
from app.domain.live.trial import TrialMode, TrialState, validate_transition
from app.domain.live.values import canonical_hash, canonical_json


class RuntimeLeaseError(RuntimeError):
    """Runtime ownership is unavailable, stale, or improperly configured."""


def _control_and_database_time(session: Session) -> tuple[LiveRuntimeControl, datetime]:
    control = session.execute(
        select(LiveRuntimeControl)
        .where(LiveRuntimeControl.id == "primary")
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if control is None:
        raise RuntimeLeaseError("Live runtime control row is not initialized")
    now = session.execute(select(func.clock_timestamp())).scalar_one()
    return control, now


def acquire_runtime(session: Session, owner: UUID, lease_duration: timedelta) -> int:
    """Acquire an unowned or expired lease while holding the singleton row lock."""
    if lease_duration <= timedelta(0):
        raise ValueError("Lease duration must be positive")
    control, now = _control_and_database_time(session)
    if control.owner_uuid is not None and (
        control.lease_expires_at is None or control.lease_expires_at > now
    ):
        raise RuntimeLeaseError("Live runtime already has an unexpired owner")
    control.fence += 1
    control.revision += 1
    control.owner_uuid = owner
    control.heartbeat_at = now
    control.lease_expires_at = now + lease_duration
    control.status = "OWNED"
    control.stop_reason = None
    session.flush()
    return control.fence


def require_runtime_lease(session: Session, owner: UUID, fence: int) -> LiveRuntimeControl:
    """Lock and verify the current fencing token inside the caller's transaction."""
    control, now = _control_and_database_time(session)
    if (
        control.owner_uuid != owner
        or control.fence != fence
        or control.lease_expires_at is None
        or control.lease_expires_at <= now
    ):
        raise RuntimeLeaseError("Runtime lease expired or was fenced")
    return control


def heartbeat_runtime(session: Session, owner: UUID, fence: int, lease_duration: timedelta) -> bool:
    """Renew only an unexpired lease. The caller commits the renewal."""
    if lease_duration <= timedelta(0):
        raise ValueError("Lease duration must be positive")
    control, now = _control_and_database_time(session)
    if (
        control.owner_uuid != owner
        or control.fence != fence
        or control.lease_expires_at is None
        or control.lease_expires_at <= now
    ):
        return False
    control.heartbeat_at = now
    control.lease_expires_at = now + lease_duration
    control.revision += 1
    session.flush()
    return True


class CommandConflictError(RuntimeError):
    """A command retry changed its body or used a stale session revision."""


_COMMAND_TARGETS = {
    "START": TrialState.STARTING,
    "PAUSE": TrialState.PAUSED,
    "RESUME": TrialState.WARMING,
    "STOP": TrialState.STOPPING,
}


def create_trial(
    session: Session,
    *,
    mode: TrialMode,
    algorithm_version_id: UUID,
    feature_policy_id: UUID,
    instrument_manifest_id: UUID,
    calendar_policy_id: UUID,
    paper_policy_id: UUID | None,
    starting_capital: Decimal | None,
    algorithm_snapshot: Mapping[str, Any],
) -> LiveTrialSession:
    """Store a validated immutable definition without binding a runtime stream."""
    if mode == TrialMode.PAPER:
        if (
            paper_policy_id is None
            or not isinstance(starting_capital, Decimal)
            or not starting_capital.is_finite()
            or starting_capital <= 0
            or starting_capital.adjusted() >= 18
            or starting_capital != starting_capital.quantize(Decimal("0.0000000001"))
        ):
            raise LiveDomainError("PAPER requires a policy and exact positive starting capital")
    elif mode != TrialMode.SHADOW or paper_policy_id is not None or starting_capital is not None:
        raise LiveDomainError("SHADOW cannot carry a paper policy or capital")

    policy_ids = {
        PolicyKind.FEATURE: feature_policy_id,
        PolicyKind.INSTRUMENT_MANIFEST: instrument_manifest_id,
        PolicyKind.CALENDAR: calendar_policy_id,
    }
    if paper_policy_id is not None:
        policy_ids[PolicyKind.PAPER] = paper_policy_id
    policies: dict[str, Any] = {}
    for kind, policy_id in policy_ids.items():
        policy = session.get(LivePolicy, policy_id)
        if policy is None:
            raise LiveDomainError(f"Missing {kind} policy")
        snapshot = validate_policy_snapshot(
            policy,
            expected_kind=kind,
            fixture_algorithm=algorithm_snapshot.get("fixture_only", True),
            provisional_model2=algorithm_snapshot.get("model2_provisional") is True,
        )
        policies[kind] = {
            "id": str(policy_id),
            "version": snapshot.version,
            "hash": snapshot.body_hash,
            "body": json.loads(snapshot.body_json),
            "fixture_only": snapshot.fixture_only,
            "approval_identity": policy.approval_identity,
            "approval_at": policy.approval_at,
            "approval_source": policy.approval_source,
        }
    instruments = list(
        session.scalars(
            select(LiveInstrumentSnapshot)
            .join(
                LivePolicyInstrument,
                LivePolicyInstrument.instrument_snapshot_id == LiveInstrumentSnapshot.id,
            )
            .where(LivePolicyInstrument.policy_id == instrument_manifest_id)
            .order_by(LiveInstrumentSnapshot.id)
        )
    )
    if not instruments or len({item.provider_key for item in instruments}) != len(instruments):
        raise LiveDomainError("Manifest must bind one snapshot per provider key")
    instrument_ids = [str(item.id) for item in instruments]
    if (
        policies[PolicyKind.INSTRUMENT_MANIFEST]["body"].get("instrument_snapshot_ids")
        != instrument_ids
    ):
        raise LiveDomainError("Manifest body does not match its instrument references")
    definition = {
        "algorithm_version_id": str(algorithm_version_id),
        "algorithm": algorithm_snapshot,
        "mode": mode,
        "starting_capital": starting_capital,
        "policies": policies,
        "instruments": [
            {"id": str(item.id), "provider_key": item.provider_key, "hash": item.content_hash}
            for item in instruments
        ],
    }
    trial = LiveTrialSession(
        mode=mode,
        state=TrialState.CREATED,
        algorithm_version_id=algorithm_version_id,
        definition=json.loads(canonical_json(definition)),
        definition_hash=canonical_hash(definition),
        paper_policy_id=paper_policy_id,
        starting_capital=starting_capital,
        checkpoint={},
        checkpoint_version="stockbot.live-state.v1",
        checkpoint_hash=canonical_hash({}),
    )
    session.add(trial)
    session.flush()
    return trial


def accept_command(
    session: Session,
    *,
    session_id: UUID,
    principal: str,
    idempotency_key: str,
    command: str,
    expected_revision: int,
    request_body: dict[str, Any],
) -> LiveTrialCommand:
    """Persist one retryable command; caller commits or rolls back the transaction."""
    if not principal or not idempotency_key or expected_revision < 0:
        raise ValueError("Principal, key and nonnegative revision are required")
    if command not in _COMMAND_TARGETS:
        raise ValueError("Unknown live trial command")
    request_hash = canonical_hash(
        {
            "session_id": str(session_id),
            "command": command,
            "expected_revision": expected_revision,
            "body": request_body,
        }
    )
    existing = session.execute(
        select(LiveTrialCommand).where(
            LiveTrialCommand.principal == principal,
            LiveTrialCommand.idempotency_key == idempotency_key,
        )
    ).scalar_one_or_none()
    if existing is not None:
        if existing.request_hash != request_hash:
            raise CommandConflictError("Idempotency key was used for a different request")
        return existing
    trial = session.execute(
        select(LiveTrialSession).where(LiveTrialSession.id == session_id).with_for_update()
    ).scalar_one()
    # Another transaction may have accepted this key while this one waited.
    existing = session.execute(
        select(LiveTrialCommand).where(
            LiveTrialCommand.principal == principal,
            LiveTrialCommand.idempotency_key == idempotency_key,
        )
    ).scalar_one_or_none()
    if existing is not None:
        if existing.request_hash != request_hash:
            raise CommandConflictError("Idempotency key was used for a different request")
        return existing
    if trial.revision != expected_revision:
        raise CommandConflictError("Session revision is stale")
    statement = (
        insert(LiveTrialCommand)
        .values(
            id=uuid4(),
            session_id=session_id,
            command=command,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            request_body=json.loads(canonical_json(request_body)),
            expected_revision=expected_revision,
            principal=principal,
            status="PENDING",
            accepted_at=func.clock_timestamp(),
        )
        .on_conflict_do_nothing(index_elements=["principal", "idempotency_key"])
        .returning(LiveTrialCommand.id)
    )
    inserted_id = session.execute(statement).scalar_one_or_none()
    if inserted_id is not None:
        return session.execute(
            select(LiveTrialCommand).where(LiveTrialCommand.id == inserted_id)
        ).scalar_one()
    existing = session.execute(
        select(LiveTrialCommand).where(
            LiveTrialCommand.principal == principal,
            LiveTrialCommand.idempotency_key == idempotency_key,
        )
    ).scalar_one()
    if existing.request_hash != request_hash:
        raise CommandConflictError("Idempotency key was used for a different request")
    return existing


class TransitionConflictError(RuntimeError):
    """A checkpoint was computed from stale or unrelated trial inputs."""


def load_session_for_transition(session: Session, session_id: UUID) -> LiveTrialSession:
    """Read the checkpoint without locking while a reducer computes its result."""
    return session.execute(
        select(LiveTrialSession).where(LiveTrialSession.id == session_id)
    ).scalar_one()


def _lock_trial(session: Session, session_id: UUID) -> LiveTrialSession:
    return session.execute(
        select(LiveTrialSession)
        .where(LiveTrialSession.id == session_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()


def _append_trial_event(
    session: Session,
    trial: LiveTrialSession,
    *,
    event_type: str,
    payload: dict[str, Any],
    command_id: UUID | None = None,
    decision_id: UUID | None = None,
) -> None:
    """Allocate a sequence while the caller holds the trial row lock."""
    sequence = session.scalar(
        select(func.max(LiveTrialEvent.sequence)).where(LiveTrialEvent.session_id == trial.id)
    )
    session.add(
        LiveTrialEvent(
            session_id=trial.id,
            sequence=(sequence or 0) + 1,
            event_type=event_type,
            payload=json.loads(canonical_json(payload)),
            version="stockbot.live-state.v1",
            command_id=command_id,
            decision_id=decision_id,
        )
    )
    session.flush()


def apply_command(
    session: Session,
    *,
    owner: UUID,
    fence: int,
    command_id: UUID,
    barrier_sequence: int,
    reject_reason: str | None = None,
    result_details: dict[str, Any] | None = None,
) -> LiveTrialCommand:
    """Apply a committed barrier once, with command result and lifecycle evidence."""
    require_runtime_lease(session, owner, fence)
    command = session.execute(
        select(LiveTrialCommand)
        .where(LiveTrialCommand.id == command_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()
    if command.status != "PENDING":
        return command
    trial = _lock_trial(session, command.session_id)
    barrier = session.get(LiveInputEvent, barrier_sequence)
    if (
        barrier is None
        or barrier.kind != "COMMAND_BARRIER"
        or barrier.origin != "OPERATOR"
        or barrier.payload.get("command_id") != str(command.id)
    ):
        raise TransitionConflictError("Command must reference its committed operator barrier")
    current, target = TrialState(trial.state), _COMMAND_TARGETS[command.command]
    cross_stream_stop = (
        command.command == "STOP"
        and current == TrialState.PAUSED
        and barrier.stream_id != trial.current_stream_id
    )
    if barrier_sequence <= trial.cursor or (
        command.command not in {"START", "RESUME"}
        and barrier.stream_id != trial.current_stream_id
        and not cross_stream_stop
        and reject_reason is None
    ):
        raise TransitionConflictError("Command barrier is outside the current trial cut")

    reason = reject_reason
    try:
        validate_transition(current, target, explicit_resume=command.command == "RESUME")
    except LiveDomainError:
        reason = "INVALID_TRANSITION"
    if trial.revision != command.expected_revision:
        reason = "STALE_REVISION"
    if target in {TrialState.STARTING, TrialState.WARMING}:
        from app.db.models.option_strategy import OptionStrategyInstance

        instance = session.get(OptionStrategyInstance, trial.id)
        active = (
            select(func.count())
            .select_from(LiveTrialSession)
            .where(LiveTrialSession.state.in_(["STARTING", "WARMING", "RUNNING", "STOPPING"]))
        )
        if instance is not None:
            active = active.join(
                OptionStrategyInstance, OptionStrategyInstance.session_id == LiveTrialSession.id
            ).where(
                OptionStrategyInstance.owner == instance.owner,
                OptionStrategyInstance.model == instance.model,
                OptionStrategyInstance.index_name == instance.index_name,
                OptionStrategyInstance.shadow == instance.shadow,
            )
            if instance.shadow:
                active = active.where(
                    OptionStrategyInstance.configuration == instance.configuration
                )
        active_count = session.scalar(active)
        if active_count:
            reason = reason or "CAPACITY_REACHED"

    command.barrier_sequence = barrier_sequence
    command.applied_at = session.scalar(select(func.clock_timestamp()))
    command.status = "REJECTED" if reason else "APPLIED"
    command.result = (
        {"reason": reason} if reason else {"state": target.value} | (result_details or {})
    )
    session.flush()
    _append_trial_event(
        session,
        trial,
        event_type=f"COMMAND_{command.status}",
        command_id=command.id,
        payload={
            "command": command.command,
            "stream_id": str(barrier.stream_id),
            "barrier_sequence": barrier_sequence,
            "result": command.result,
        },
    )
    if reason is None:
        if target in {TrialState.STARTING, TrialState.WARMING}:
            if session.get(LiveSessionStream, (trial.id, barrier.stream_id)) is None:
                session.add(LiveSessionStream(session_id=trial.id, stream_id=barrier.stream_id))
                session.flush()
            trial.current_stream_id = barrier.stream_id
        if target == TrialState.STARTING:
            trial.started_at = command.applied_at
        trial.state = target
        if not cross_stream_stop:
            trial.cursor = barrier_sequence
        trial.revision += 1
        session.flush()
    return command


def commit_transition(
    session: Session,
    *,
    owner: UUID,
    fence: int,
    session_id: UUID,
    stream_id: UUID,
    expected_revision: int,
    expected_cursor: int,
    new_cursor: int,
    checkpoint: dict[str, Any],
    checkpoint_version: str,
    decisions: list[LiveDecision],
    allow_paused: bool = False,
) -> LiveTrialSession:
    """Stage a fenced checkpoint and its decisions atomically; caller commits."""
    checkpoint_bytes = canonical_json(checkpoint)
    if len(checkpoint_bytes) > 1024 * 1024 or not checkpoint_version:
        raise ValueError("Invalid checkpoint version or size")
    if new_cursor <= expected_cursor:
        raise TransitionConflictError("Checkpoint cursor must advance")
    require_runtime_lease(session, owner, fence)
    trial = _lock_trial(session, session_id)
    if (
        trial.revision != expected_revision
        or trial.cursor != expected_cursor
        or trial.current_stream_id != stream_id
        or trial.state not in ({"RUNNING", "PAUSED"} if allow_paused else {"RUNNING"})
    ):
        raise TransitionConflictError("Session state, revision, stream or cursor changed")
    input_exists = session.execute(
        select(LiveInputEvent.sequence).where(
            LiveInputEvent.stream_id == stream_id, LiveInputEvent.sequence == new_cursor
        )
    ).scalar_one_or_none()
    if input_exists is None:
        raise TransitionConflictError("Checkpoint cursor is not a committed input in this stream")
    if any(
        decision.session_id != session_id
        or decision.stream_id != stream_id
        or not expected_cursor < decision.source_sequence <= new_cursor
        for decision in decisions
    ):
        raise TransitionConflictError("Decision is outside this session and input range")
    session.add_all(decisions)
    session.flush()
    for decision in decisions:
        _append_trial_event(
            session, trial, event_type="DECISION", payload={}, decision_id=decision.id
        )
    trial.cursor = new_cursor
    trial.revision += 1
    trial.checkpoint = json.loads(checkpoint_bytes)
    trial.checkpoint_version = checkpoint_version
    trial.checkpoint_hash = canonical_hash(checkpoint)
    session.flush()
    return trial


def append_inputs(
    session: Session, *, owner: UUID, fence: int, events: list[LiveInputEvent]
) -> list[LiveInputEvent]:
    """Stage one ordered batch under the runtime fence; caller commits it."""
    if not 1 <= len(events) <= 100:
        raise ValueError("Input batch must contain between 1 and 100 events")
    if any(item.sequence is not None for item in events):
        raise ValueError("Input sequence must be assigned by PostgreSQL")
    if len({(item.stream_id, item.runtime_epoch) for item in events}) != 1:
        raise ValueError("An input batch must belong to one stream epoch")
    require_runtime_lease(session, owner, fence)
    committed = []
    for item in events:
        InputEnvelope(
            stream_id=item.stream_id,
            runtime_epoch=item.runtime_epoch,
            sequence=1,  # Validation before PostgreSQL assigns its sequence.
            kind=InputKind(item.kind),
            instrument_key=item.instrument_key,
            source_at=item.source_at,
            received_at=item.received_at,
            available_at=item.available_at,
            ingress_monotonic_ns=item.ingress_monotonic_ns,
            connection_generation=item.connection_generation,
            origin=InputOrigin(item.origin),
            content_hash=item.content_hash,
            payload=item.payload,
            quality=tuple(item.quality),
            system_event_key=item.system_event_key,
            schema_version=item.schema_version,
        )
        item.payload = json.loads(canonical_json(item.payload))
        item.quality = json.loads(canonical_json(item.quality))
        if item.system_event_key is not None:
            previous = session.scalar(
                select(LiveInputEvent).where(
                    LiveInputEvent.system_event_key == item.system_event_key
                )
            )
            if previous is not None:
                if (
                    previous.content_hash != item.content_hash
                    or previous.stream_id != item.stream_id
                    or previous.runtime_epoch != item.runtime_epoch
                    or previous.kind != item.kind
                    or previous.origin != item.origin
                    or previous.payload != item.payload
                ):
                    raise TransitionConflictError("System event key has different evidence")
                committed.append(previous)
                continue
        session.add(item)
        session.flush([item])
        committed.append(item)
    return committed


def list_inputs(
    session: Session, *, stream_id: UUID, after: int, limit: int
) -> list[LiveInputEvent]:
    """Read a bounded ordered page; sequence numbers may have gaps."""
    if after < 0 or not 1 <= limit <= 500:
        raise ValueError("Invalid input page bounds")
    return list(
        session.scalars(
            select(LiveInputEvent)
            .where(LiveInputEvent.stream_id == stream_id, LiveInputEvent.sequence > after)
            .order_by(LiveInputEvent.sequence)
            .limit(limit)
        )
    )


def list_decisions(
    session: Session, *, session_id: UUID, after_sequence: int, after_ordinal: int, limit: int
) -> list[LiveDecision]:
    """Use both sequence and ordinal so pages cannot skip a decision group."""
    if after_sequence < 0 or after_ordinal < -1 or not 1 <= limit <= 500:
        raise ValueError("Invalid decision page bounds")
    return list(
        session.scalars(
            select(LiveDecision)
            .where(
                LiveDecision.session_id == session_id,
                or_(
                    LiveDecision.source_sequence > after_sequence,
                    and_(
                        LiveDecision.source_sequence == after_sequence,
                        LiveDecision.ordinal > after_ordinal,
                    ),
                ),
            )
            .order_by(LiveDecision.source_sequence, LiveDecision.ordinal)
            .limit(limit)
        )
    )


def list_trial_events(
    session: Session, *, session_id: UUID, after: int, limit: int
) -> list[LiveTrialEvent]:
    if after < 0 or not 1 <= limit <= 500:
        raise ValueError("Invalid trial event page bounds")
    return list(
        session.scalars(
            select(LiveTrialEvent)
            .where(LiveTrialEvent.session_id == session_id, LiveTrialEvent.sequence > after)
            .order_by(LiveTrialEvent.sequence)
            .limit(limit)
        )
    )
