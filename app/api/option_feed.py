"""Scoped transport observations, separate from basket execution qualification."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.option_inspection import trial_summary
from app.api.schemas.option_trials import OptionFeedStatus
from app.db.models.live import LiveInputEvent, LiveRuntimeControl, LiveStream, LiveTrialSession
from app.db.models.option_market import OptionMarketPreparation
from app.domain.live.errors import LiveDomainError
from app.domain.live.option_strategy import OptionCheckpoint, StrategyBinding
from app.infrastructure.live.option_preparation_store import preparation_summary


def transport_status(
    *,
    now: datetime,
    lease_valid: bool,
    ended: bool,
    scoped: bool,
    update: LiveInputEvent | None,
    gap: LiveInputEvent | None,
    generation: int | None,
    cursor: int,
    recovering: bool,
) -> Any:
    if ended:
        return "ENDED"
    if not scoped:
        return "UNKNOWN_SCOPE"
    if update and update.received_at > now:
        return "CLOCK_INVALID"
    if gap and (update is None or gap.sequence > update.sequence):
        return "INTERRUPTED"
    if recovering or (gap is not None and gap.sequence > cursor):
        return "RECOVERING"
    if update is None:
        return "WAITING"
    if (
        lease_valid
        and generation == update.connection_generation
        and (0 <= (now - update.received_at).total_seconds() <= 2)
    ):
        return "RECEIVING"
    return "STALE"


def read_feed(
    session: Session,
    trial: LiveTrialSession,
    binding: StrategyBinding,
    checkpoint: OptionCheckpoint,
    *,
    recovering: bool,
) -> OptionFeedStatus:
    now = session.scalar(select(func.clock_timestamp()))
    assert now is not None
    keys = {
        leg.key
        for basket in (
            checkpoint.position.basket if checkpoint.position else None,
            checkpoint.pending_request.basket if checkpoint.pending_request else None,
        )
        if basket
        for leg in basket.legs
    }
    preparation_id = trial.definition["algorithm"].get("market_preparation_id")
    if preparation_id:
        preparation = session.get(OptionMarketPreparation, UUID(preparation_id))
        if (
            preparation is None
            or preparation.owner != binding.scope.owner
            or preparation.index_name != binding.scope.index
        ):
            raise LiveDomainError("Feed preparation belongs to another scope")
        preparation_summary(preparation)
        keys.update(preparation.body["subscription_keys"])
    if len(keys) > 10_000 or any(not isinstance(key, str) or not key for key in keys):
        raise LiveDomainError("Feed scope is invalid or oversized")
    control = session.get(LiveRuntimeControl, "primary")
    lease_valid = bool(
        control
        and control.owner_uuid
        and control.status == "OWNED"
        and control.lease_expires_at
        and control.lease_expires_at > now
    )
    stream = session.get(LiveStream, trial.current_stream_id) if trial.current_stream_id else None
    update, gap, generation = None, None, None
    if stream is not None:
        if (
            checkpoint.runtime_epoch is not None
            and checkpoint.runtime_epoch != stream.runtime_epoch
        ):
            raise LiveDomainError("Feed checkpoint capture identity is invalid")
        base = select(LiveInputEvent).where(
            LiveInputEvent.stream_id == stream.id,
            LiveInputEvent.runtime_epoch == stream.runtime_epoch,
        )
        if keys:
            update = session.scalar(
                base.where(
                    LiveInputEvent.kind == "QUOTE_PATCH",
                    LiveInputEvent.origin == "WS_UPDATE",
                    LiveInputEvent.instrument_key.in_(sorted(keys)),
                )
                .order_by(LiveInputEvent.sequence.desc())
                .limit(1)
            )
        gap = session.scalar(
            base.where(LiveInputEvent.kind == "GAP")
            .order_by(LiveInputEvent.sequence.desc())
            .limit(1)
        )
        boundary = session.scalar(
            base.where(
                LiveInputEvent.origin.in_(("WS_UPDATE", "WS_INITIAL_SNAPSHOT")),
                LiveInputEvent.connection_generation > 0,
            )
            .order_by(LiveInputEvent.sequence.desc())
            .limit(1)
        )
        generation = boundary.connection_generation if boundary else None
    return OptionFeedStatus(
        trial=trial_summary(trial, binding),
        as_of=now,
        stream_id=trial.current_stream_id,
        status=transport_status(
            now=now,
            lease_valid=lease_valid,
            ended=trial.state in {"STOPPED", "FAILED"} or bool(stream and stream.ended_at),
            scoped=bool(keys),
            update=update,
            gap=gap,
            generation=generation,
            cursor=checkpoint.sequence,
            recovering=recovering,
        ),
        runtime_lease_valid=lease_valid,
        checkpoint_at=checkpoint.available_at,
        last_scoped_update_at=update.received_at if update else None,
        last_scoped_update_sequence=update.sequence if update else None,
        connection_generation=generation,
        recovery_blocked=recovering,
        scoped_keys=sorted(keys),
    )
