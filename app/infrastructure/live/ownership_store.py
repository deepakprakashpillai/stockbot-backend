"""Fenced ownership, continuity evidence and restart recovery in PostgreSQL."""

from datetime import datetime
from uuid import uuid4

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.application.live.ownership import LEASE_DURATION, CaptureGap, RuntimeLease
from app.db.models.live import LiveInputEvent, LiveQualityInterval, LiveStream, LiveTrialSession
from app.db.repositories.live import (
    acquire_runtime,
    append_inputs,
    heartbeat_runtime,
    require_runtime_lease,
)
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.values import canonical_hash


def _database_now(session: Session) -> datetime:
    current = session.execute(select(func.clock_timestamp())).scalar_one()
    if not isinstance(current, datetime) or current.utcoffset() is None:
        raise RuntimeError("PostgreSQL returned an invalid runtime timestamp")
    return current


def _pause_active(session: Session, reason: str) -> None:
    session.execute(
        text("""
        UPDATE paper_intents SET state='CANCELLED',reason=:reason
        WHERE state IN ('PENDING_ACTIVATION','ACTIVE') AND EXISTS (
            SELECT 1 FROM live_trial_sessions t WHERE t.id=paper_intents.session_id
            AND t.state IN ('STARTING','WARMING','RUNNING','PAUSED')
        )
        AND NOT EXISTS (SELECT 1 FROM option_strategy_instances o
            WHERE o.session_id=paper_intents.session_id)
    """),
        {"reason": reason},
    )
    active = session.scalars(
        select(LiveTrialSession)
        .where(LiveTrialSession.state.in_(("STARTING", "WARMING", "RUNNING")))
        .order_by(LiveTrialSession.id)
        .with_for_update()
    )
    for trial in active:
        trial.state = "PAUSED"
        trial.reason = reason
        trial.revision += 1


def _record_gap(
    session: Session,
    lease: RuntimeLease,
    stream: LiveStream,
    gap: CaptureGap,
    now: datetime,
) -> None:
    started = min(gap.started_at, now)
    body = {
        "cause": gap.cause,
        "started_at": started.isoformat(),
        "declared_started_at": gap.started_at.isoformat(),
    }
    row = append_inputs(
        session,
        owner=lease.owner,
        fence=lease.fence,
        events=[
            LiveInputEvent(
                stream_id=stream.id,
                runtime_epoch=stream.runtime_epoch,
                schema_version="stockbot.live-input.v1",
                kind=InputKind.GAP,
                origin=InputOrigin.SYSTEM,
                received_at=now,
                available_at=now,
                ingress_monotonic_ns=0,
                connection_generation=0,
                payload=body,
                quality=[gap.cause],
                content_hash=canonical_hash(body),
                system_event_key=f"stream-end:{stream.id}",
            )
        ],
    )[0]
    session.add(
        LiveQualityInterval(
            stream_id=stream.id,
            start_sequence=row.sequence,
            started_at=started,
            cause=gap.cause,
            continuity_impact="CAPTURE_INTERRUPTED",
        )
    )


class PostgresOwnership:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def start(self, *, decoder_digest: str, config_hash: str, metadata_hash: str) -> RuntimeLease:
        owner, stream_id, epoch = uuid4(), uuid4(), uuid4()
        with self._factory.begin() as session:
            fence = acquire_runtime(session, owner, LEASE_DURATION)
            lease = RuntimeLease(owner, fence, stream_id, epoch)
            now = _database_now(session)
            _pause_active(session, "RECOVERY_REQUIRED")
            previous = session.scalar(
                select(LiveStream)
                .order_by(LiveStream.created_at.desc(), LiveStream.id.desc())
                .limit(1)
            )
            if previous is not None and previous.ended_at is None:
                last_received_at = session.scalar(
                    select(LiveInputEvent.received_at)
                    .where(LiveInputEvent.stream_id == previous.id)
                    .order_by(LiveInputEvent.sequence.desc())
                    .limit(1)
                )
                _record_gap(
                    session,
                    lease,
                    previous,
                    CaptureGap(
                        "RECOVERY_REQUIRED", min(last_received_at or previous.started_at, now)
                    ),
                    now,
                )
                previous.ended_at = now
            session.add(
                LiveStream(
                    id=stream_id,
                    runtime_epoch=epoch,
                    provider="upstox",
                    started_at=now,
                    decoder_digest=decoder_digest,
                    config_hash=config_hash,
                    metadata_hash=metadata_hash,
                    gap_summary={"previous_stream_id": str(previous.id)} if previous else {},
                )
            )
        return lease

    def renew(self, lease: RuntimeLease) -> bool:
        with self._factory.begin() as session:
            return heartbeat_runtime(session, lease.owner, lease.fence, LEASE_DURATION)

    def finish(self, lease: RuntimeLease, reason: str, gap: CaptureGap | None) -> None:
        with self._factory.begin() as session:
            control = require_runtime_lease(session, lease.owner, lease.fence)
            stream = session.get(LiveStream, lease.stream)
            if stream is None or stream.runtime_epoch != lease.epoch or stream.ended_at is not None:
                raise RuntimeError("Runtime cannot finalize an inactive stream")
            now = _database_now(session)
            if gap is not None:
                _record_gap(session, lease, stream, gap, now)
            _pause_active(session, reason)
            stream.ended_at = now
            control.status = "PAUSED"
            control.stop_reason = reason
            control.owner_uuid = None
            control.lease_expires_at = None
            control.revision += 1
