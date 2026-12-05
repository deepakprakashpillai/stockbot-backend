"""Read committed provider-completed index candles for one saved expanded session."""

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.application.live.option_period_reporting import period_bounds
from app.db.models.live import LiveInputEvent, LiveSessionStream, LiveTrialSession
from app.db.models.option_market import OptionMarketPreparation
from app.domain.live.events import InputKind
from app.domain.live.option_strategy import StrategyBinding
from app.infrastructure.live.option_preparation import OptionMarketProfile
from app.infrastructure.live.option_preparation_store import preparation_summary

MAX_CANDLE_ROWS = 5_000
MAX_CANDLE_DAYS = 31
PRICE_FIELDS = ("open", "high", "low", "close")


def series_key(
    session: Session, trial: LiveTrialSession, binding: StrategyBinding, series: str
) -> str | None:
    identity = trial.definition["algorithm"].get("market_preparation_id")
    if not identity:
        return None
    preparation = session.get(OptionMarketPreparation, UUID(identity))
    if (
        preparation is None
        or preparation.owner != binding.scope.owner
        or preparation.index_name != binding.scope.index
    ):
        raise ValueError("Candle preparation scope mismatch")
    preparation_summary(preparation)
    profile = OptionMarketProfile.model_validate(preparation.body["profile"])
    return profile.spot_key if series == "SPOT" else profile.vix_key


def read_candles(
    session: Session,
    trial: LiveTrialSession,
    binding: StrategyBinding,
    series: Literal["SPOT", "VIX"],
    first: date,
    last: date,
) -> tuple[str | None, list[dict[str, Any]], bool, int]:
    """Latest committed revision per bar start, through the session's evaluated cursor.

    Returns (instrument key, candles, truncated, incomplete bars skipped).
    """
    if (last - first).days >= MAX_CANDLE_DAYS:
        raise ValueError("Candle range exceeds its bound")
    start, end = period_bounds(first, last)
    key = series_key(session, trial, binding, series)
    if key is None:
        return None, [], False, 0
    rows = session.scalars(
        select(LiveInputEvent)
        .join(LiveSessionStream, LiveSessionStream.stream_id == LiveInputEvent.stream_id)
        .where(
            LiveSessionStream.session_id == trial.id,
            LiveInputEvent.sequence <= trial.cursor,
            LiveInputEvent.kind == InputKind.BAR_FINAL,
            LiveInputEvent.instrument_key == key,
            # source_at is the bar end, which may equal the next midnight.
            LiveInputEvent.source_at > start,
            LiveInputEvent.source_at <= end,
        )
        .order_by(LiveInputEvent.sequence)
        .limit(MAX_CANDLE_ROWS + 1)
    ).all()
    truncated = len(rows) > MAX_CANDLE_ROWS
    latest: dict[datetime, dict[str, Any]] = {}
    incomplete = 0
    for row in rows[:MAX_CANDLE_ROWS]:
        payload = row.payload
        if any(payload.get(field) is None for field in ("start", "end", *PRICE_FIELDS)):
            incomplete += 1
            continue
        volume = payload.get("volume")
        try:
            prices = {field: Decimal(str(payload[field])) for field in PRICE_FIELDS}
            amount = None if volume is None else Decimal(str(volume))
        except InvalidOperation as exc:
            raise ValueError("Committed bar has a non-numeric price") from exc
        # Later sequences are later revisions of the same provider bar.
        latest[datetime.fromisoformat(str(payload["start"]))] = {
            "start": payload["start"],
            "end": payload["end"],
            **prices,
            "volume": amount,
            "revision_sequence": row.sequence,
        }
    return key, [latest[moment] for moment in sorted(latest)], truncated, incomplete
