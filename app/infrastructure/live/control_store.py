"""Apply commands in journal order and arm committed fixture intents."""

from collections.abc import Sequence
from datetime import UTC, datetime
from time import monotonic_ns
from uuid import UUID

from sqlalchemy import String, case, or_, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.application.live.algorithms import context_for_fixture_version
from app.application.live.ingestion import PendingInput
from app.application.live.ownership import RuntimeLease
from app.application.live.recovery import resume_blocker
from app.db.models.algorithms import AlgorithmVersion
from app.db.models.live import (
    LiveInputEvent,
    LiveQualityInterval,
    LiveTrialCommand,
    LiveTrialSession,
)
from app.db.models.option_strategy import OptionStrategyInstance
from app.db.repositories.live import apply_command, require_runtime_lease
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.values import canonical_hash, canonical_json
from app.infrastructure.live.paper_store import cancel_outstanding


def control_input(
    factory: sessionmaker[Session], lease: RuntimeLease, *, fixture: bool = True
) -> PendingInput | None:
    """Select the next durable control request with no unbounded in-memory backlog."""
    with factory() as session:
        expanded = select(OptionStrategyInstance.session_id).where(
            OptionStrategyInstance.session_id == LiveTrialSession.id
        ).exists()
        command = session.scalar(
            select(LiveTrialCommand)
            .join(LiveTrialSession, LiveTrialSession.id == LiveTrialCommand.session_id)
            .where(
                or_(
                    LiveTrialSession.definition["algorithm"]["model2_provisional"].astext == "true",
                    expanded,
                )
                if not fixture
                else (~expanded & LiveTrialSession.definition["algorithm"][
                    "model2_provisional"
                ].astext.is_distinct_from("true")),
                LiveTrialCommand.status == "PENDING",
                ~select(LiveInputEvent.sequence)
                .where(
                    LiveInputEvent.stream_id == lease.stream,
                    LiveInputEvent.system_event_key
                    == ("command:" + LiveTrialCommand.id.cast(String) + ":" + str(lease.epoch)),
                )
                .exists(),
            )
            .order_by(
                case((LiveTrialCommand.command.in_(("PAUSE", "STOP")), 0), else_=1),
                LiveTrialCommand.accepted_at,
                LiveTrialCommand.id,
            )
            .limit(1)
        )
        if command is not None:
            return PendingInput(
                InputKind.COMMAND_BARRIER,
                InputOrigin.OPERATOR,
                datetime.now(UTC),
                monotonic_ns(),
                1,
                canonical_json({"command_id": str(command.id)}),
                system_event_key=f"command:{command.id}:{lease.epoch}",
                quality=("FIXTURE_ONLY",) if fixture else (),
            )
        if not fixture:
            return None
        intent = session.execute(
            text("""
            SELECT i.id FROM paper_intents i
            JOIN live_trial_sessions t ON t.id=i.session_id
            WHERE i.stream_id=:stream AND i.state='PENDING_ACTIVATION'
              AND t.state='RUNNING' AND t.current_stream_id=:stream
              AND i.expires_at>clock_timestamp()
              AND NOT EXISTS (
                SELECT 1 FROM live_input_events e
                WHERE e.system_event_key='intent-activation:' || CAST(i.id AS text)
              )
            ORDER BY i.expires_at,i.id LIMIT 1
        """),
            {"stream": lease.stream},
        ).scalar_one_or_none()
    if intent is None:
        return None
    now = datetime.now(UTC)
    return PendingInput(
        InputKind.INTENT_ACTIVATION,
        InputOrigin.SYSTEM,
        now,
        monotonic_ns(),
        1,
        canonical_json({"intent_id": str(intent), "armed_at": now}),
        system_event_key=f"intent-activation:{intent}",
        quality=("FIXTURE_ONLY",),
    )


def apply_fixture_barrier(
    factory: sessionmaker[Session], lease: RuntimeLease, event: InputEnvelope
) -> None:
    command_id = UUID(str(event.payload["command_id"]))
    with factory.begin() as session:
        require_runtime_lease(session, lease.owner, lease.fence)
        command = session.get(LiveTrialCommand, command_id)
        if command is None or command.status != "PENDING":
            return
        trial = session.get(LiveTrialSession, command.session_id)
        if trial is None:
            return
        reject = None
        gaps: Sequence[LiveQualityInterval] = ()
        if command.command in {"START", "RESUME"}:
            version = session.get(AlgorithmVersion, trial.algorithm_version_id)
            try:
                if version is None:
                    raise ValueError("Missing fixture version")
                context_for_fixture_version(version, mode=trial.mode)
            except ValueError:
                reject = "UNSUPPORTED_ALGORITHM_VERSION"
        if command.command == "RESUME":
            gaps = session.scalars(
                select(LiveQualityInterval)
                .where(
                    LiveQualityInterval.stream_id == trial.current_stream_id,
                    LiveQualityInterval.ended_at.is_(None),
                    LiveQualityInterval.acknowledgement.is_(None),
                )
                .limit(33)
            ).all()
            held = (
                session.execute(
                    text("""
                SELECT 1 FROM paper_positions WHERE session_id=:id
                AND status IN ('OPEN','UNRESOLVED') LIMIT 1
            """),
                    {"id": trial.id},
                ).first()
                is not None
            )
            reject = reject or resume_blocker(
                [gap.id for gap in gaps],
                command.request_body.get("acknowledged_gap_ids", []),
                has_open_position=held,
            )
        if command.command == "PAUSE" and trial.current_stream_id != lease.stream:
            reject = "RECOVERY_REQUIRED"
        details = {}
        if command.command == "STOP":
            positions = (
                session.execute(
                    text("""
                SELECT count(*) FILTER (WHERE status='OPEN') AS open_position_count,
                       count(*) FILTER (WHERE status='UNRESOLVED') AS unresolved_count
                FROM paper_positions WHERE session_id=:id
            """),
                    {"id": trial.id},
                )
                .mappings()
                .one()
            )
            details = dict(positions) | {"state": "STOPPED"}
        applied = apply_command(
            session,
            owner=lease.owner,
            fence=lease.fence,
            command_id=command_id,
            barrier_sequence=event.sequence,
            reject_reason=reject,
            result_details=details,
        )
        if applied.status != "APPLIED":
            return
        for gap in gaps:
            gap.acknowledgement = {
                "command_id": str(command.id),
                "acknowledged_at": event.available_at.isoformat(),
            }
        if command.command in {"PAUSE", "STOP"}:
            cancel_outstanding(session, trial.id, f"SESSION_{trial.state}")
            if trial.state == "STOPPING":
                trial.state = "STOPPED"
                trial.ended_at = event.available_at
                trial.revision += 1
            return
        if trial.state == "STARTING":
            trial.state = "WARMING"
            trial.revision += 1
            session.flush()
        # Require both fresh fixture status and index snapshot before enabling reduction.
        trial.checkpoint = {}
        trial.checkpoint_hash = canonical_hash({})
        trial.reason = "AWAITING_FIXTURE_SNAPSHOT"
        trial.revision += 1
