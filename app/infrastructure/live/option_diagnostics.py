"""Read bounded, scoped journal inputs across a session's retained captures."""

from datetime import date
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.application.live.option_execution_checkpoint import OptionExecutionCheckpoint
from app.application.live.option_measurement import MAX_MEASUREMENT_ROWS, measure_inputs
from app.application.live.option_period_reporting import period_bounds
from app.db.models.live import LiveInputEvent, LiveSessionStream, LiveTrialSession
from app.db.models.option_market import OptionMarketPreparation
from app.domain.live.option_strategy import OptionCheckpoint, StrategyBinding
from app.infrastructure.live.input_store import as_envelope
from app.infrastructure.live.option_preparation_store import preparation_summary


def read_measurement(
    session: Session,
    trial: LiveTrialSession,
    binding: StrategyBinding,
    checkpoint: OptionCheckpoint,
    execution: OptionExecutionCheckpoint,
    first: date,
    last: date,
) -> dict:
    start, end = period_bounds(first, last)
    entries = [row.entry for row in execution.account.trades] + [
        row.entry for row in execution.account.settlements
    ]
    if execution.account.entry:
        entries.append(execution.account.entry)
    keys = {leg.key for entry in entries for leg in entry.request.basket.legs}
    for basket in (
        checkpoint.pending_request.basket if checkpoint.pending_request else None,
        checkpoint.position.basket if checkpoint.position else None,
    ):
        if basket:
            keys.update(leg.key for leg in basket.legs)
    identity = trial.definition["algorithm"].get("market_preparation_id")
    if identity:
        preparation = session.get(OptionMarketPreparation, UUID(identity))
        if (
            preparation is None
            or preparation.owner != binding.scope.owner
            or preparation.index_name != binding.scope.index
        ):
            raise ValueError("Measurement preparation scope mismatch")
        preparation_summary(preparation)
        keys.update(preparation.body["subscription_keys"])
    query = (
        select(LiveInputEvent)
        .join(LiveSessionStream, LiveSessionStream.stream_id == LiveInputEvent.stream_id)
        .where(
            LiveSessionStream.session_id == trial.id,
            LiveInputEvent.sequence <= trial.cursor,
            LiveInputEvent.available_at >= start,
            LiveInputEvent.available_at < end,
            or_(
                LiveInputEvent.kind == "GAP",
                (LiveInputEvent.kind == "QUOTE_PATCH")
                & LiveInputEvent.instrument_key.in_(sorted(keys)),
            ),
        )
        .order_by(LiveInputEvent.sequence)
        .limit(MAX_MEASUREMENT_ROWS + 1)
        .execution_options(yield_per=100)
    )
    result = session.scalars(query)
    try:
        return measure_inputs((as_envelope(row) for row in result), keys)
    finally:
        result.close()
