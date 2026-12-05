"""Causal daily-close evidence around the existing explicit-lookback ratio engine."""

from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import Field

from app.domain.live.option_calendar import OptionCalendar
from app.domain.live.option_strategy import Digest, FrozenModel, OptionIndex
from app.domain.live.option_volatility import relative_volatility
from app.domain.live.values import canonical_hash
from app.domain.model2.market import EXCHANGE_ZONE


class VerifiedDailyClose(FrozenModel):
    index: OptionIndex
    session_date: date
    close: Decimal = Field(gt=0, allow_inf_nan=False)
    available_at: datetime
    source_reference: str = Field(min_length=1, max_length=500)
    source_hash: Digest
    verified_official_close: Literal[True]
    fixture_only: bool = Field(strict=True)


class DailyCloseHistory(FrozenModel):
    version: Literal["stockbot.paired-official-daily-closes.v1"] = (
        "stockbot.paired-official-daily-closes.v1"
    )
    index: OptionIndex
    session_date: date
    observations: tuple[VerifiedDailyClose, ...] = Field(max_length=64)


class DailyRatio(FrozenModel):
    index: OptionIndex
    session_date: date
    return_count: Literal[19, 20] | None
    value: Decimal | None = None
    raw: Decimal | None = None
    sessions: tuple[date, ...] = ()
    flags: tuple[str, ...] = ()
    history_hash: Digest
    source_hashes: tuple[Digest, ...] = ()


def qualify_daily_ratio(
    history: DailyCloseHistory | None,
    *,
    index: OptionIndex,
    calendar: OptionCalendar,
    at: datetime,
    return_count: Literal[19, 20] | None,
    fixture_only: bool,
) -> DailyRatio:
    if (
        at.utcoffset() is None
        or index not in {OptionIndex.BANKNIFTY, OptionIndex.SENSEX}
        or calendar.index != index
    ):
        raise ValueError("Daily ratio requires its sourced index calendar and aware cut")
    day = at.astimezone(EXCHANGE_ZONE).date()
    session = calendar.calendar.session(day)
    if session is None or session.opens_at is None:
        raise ValueError("Daily ratio requires a sourced trading session")
    freeze = datetime.combine(day, session.opens_at, EXCHANGE_ZONE)
    history_hash = canonical_hash(
        history.model_dump(mode="json")
        if history
        else {"index": index, "session_date": day.isoformat(), "missing": True}
    )
    base = DailyRatio(
        index=index, session_date=day, return_count=return_count, history_hash=history_hash
    )
    if return_count is None:
        return base.model_copy(update={"flags": ("D02_LOOKBACK_UNRESOLVED",)})
    if return_count not in {19, 20}:
        raise ValueError("Only explicitly pinned 19/20-return hypotheses are supported")
    if history is not None and (history.index != index or history.session_date != day):
        raise ValueError("Daily history belongs to another index or session")
    pairs: dict[tuple[OptionIndex, date], Decimal] = {}
    sources = []
    for row in history.observations if history else ():
        if (
            row.index not in {index, OptionIndex.NIFTY}
            or row.session_date >= day
            or row.available_at.utcoffset() is None
            or row.available_at > min(at, freeze)
            or row.available_at.astimezone(EXCHANGE_ZONE).date() < row.session_date
            or row.fixture_only != fixture_only
        ):
            raise ValueError("Daily history contains future, foreign or unverified close evidence")
        declared_session = calendar.calendar.session(row.session_date)
        if (
            declared_session is None
            or declared_session.closes_at is None
            or row.available_at
            < datetime.combine(row.session_date, declared_session.closes_at, EXCHANGE_ZONE)
        ):
            raise ValueError("Daily close was not available after a sourced session close")
        key = (row.index, row.session_date)
        if key in pairs:
            raise ValueError("Duplicate daily close observations cannot be silently revised")
        pairs[key] = row.close
        sources.append(row.source_hash)
    past = tuple(row.session_date for row in calendar.calendar.sessions if row.session_date < day)
    values = {when: close for (name, when), close in pairs.items() if name == index}
    nifty = {when: close for (name, when), close in pairs.items() if name == OptionIndex.NIFTY}
    try:
        result = relative_volatility(
            values, nifty, as_of=day, past_sessions=past, return_count=return_count
        )
    except ValueError as exc:
        if str(exc) == "D02_UNRESOLVED_ZERO_NIFTY_VOLATILITY":
            return base.model_copy(
                update={
                    "flags": ("D02_UNRESOLVED_ZERO_NIFTY_VOLATILITY",),
                    "source_hashes": tuple(sources),
                }
            )
        raise
    return base.model_copy(
        update={
            "value": result.value,
            "raw": result.raw,
            "sessions": result.sessions,
            "flags": result.flags,
            "source_hashes": tuple(sources),
        }
    )
