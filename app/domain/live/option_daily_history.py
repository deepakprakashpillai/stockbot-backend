"""Causal daily-close evidence around the existing explicit-lookback ratio engine."""

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import Field, model_serializer

from app.domain.live.option_calendar import OptionCalendar
from app.domain.live.option_strategy import Digest, FrozenModel, OptionIndex
from app.domain.live.option_volatility import (
    DAILY_RATIO_RULES_PARTNER_2026_12_05,
    PARTNER_RETURN_COUNT,
    relative_volatility,
    relative_volatility_partner,
)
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
    rule_version: Literal["PARTNER_2026_12_05"] | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> Any:
        data = handler(self)
        if isinstance(data, dict) and data.get("rule_version") is None:
            data.pop("rule_version", None)  # legacy ratios serialize exactly as before
        return data


def qualify_daily_ratio(
    history: DailyCloseHistory | None,
    *,
    index: OptionIndex,
    calendar: OptionCalendar,
    at: datetime,
    return_count: Literal[19, 20] | None = None,
    fixture_only: bool,
    rules: Literal["PARTNER_2026_12_05"] | None = None,
) -> DailyRatio:
    """``rules`` opts into partner decision D02 (20 returns from 21 aligned closes).

    Under the partner rule ``return_count`` must be omitted (or 20); the legacy
    19/20 hypotheses and the ``D02_LOOKBACK_UNRESOLVED`` flag stay for callers
    that do not pass ``rules``.
    """
    partner = rules is not None
    if partner:
        if rules != DAILY_RATIO_RULES_PARTNER_2026_12_05 or return_count not in {
            None,
            PARTNER_RETURN_COUNT,
        }:
            raise ValueError("Unknown daily ratio rule version or conflicting return count")
        return_count = 20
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
        index=index,
        session_date=day,
        return_count=return_count,
        history_hash=history_hash,
        rule_version=rules,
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
    if partner:
        outcome = relative_volatility_partner(values, nifty, as_of=day)
        return base.model_copy(
            update={
                "value": outcome.value,
                "raw": outcome.raw,
                "sessions": outcome.sessions,
                "flags": outcome.flags,
                "source_hashes": tuple(sources),
            }
        )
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
