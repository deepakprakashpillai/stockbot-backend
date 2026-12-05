"""Relative-volatility calculation with an explicit, caller-resolved lookback."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from itertools import pairwise
from typing import Literal

DAILY_RATIO_RULES_PARTNER_2026_12_05: Literal["PARTNER_2026_12_05"] = "PARTNER_2026_12_05"
PARTNER_RETURN_COUNT = 20


@dataclass(frozen=True, slots=True)
class RelativeVolatility:
    value: Decimal
    raw: Decimal | None
    sessions: tuple[date, ...]
    flags: tuple[str, ...] = ()


def relative_volatility(
    index_closes: Mapping[date, Decimal],
    nifty_closes: Mapping[date, Decimal],
    *,
    as_of: date,
    past_sessions: tuple[date, ...],
    return_count: int,
) -> RelativeVolatility:
    """No default selects between 20 closes and 20 returns (partner decision D02).

    Identical sample counts make the sample/population variance denominator
    cancel in the ratio. Expected paired sessions come from the sourced calendar;
    dropping missing days would silently change the return horizon.
    """
    if type(return_count) is not int or return_count < 2:
        raise ValueError("An explicitly resolved return count of at least two is required")
    if past_sessions != tuple(sorted(set(past_sessions))) or any(
        day >= as_of for day in past_sessions
    ):
        raise ValueError("Ratio inputs require ordered completed daily sessions before today")
    days = past_sessions[-(return_count + 1) :]
    if len(days) != return_count + 1 or any(
        day not in index_closes or day not in nifty_closes for day in days
    ):
        return RelativeVolatility(Decimal("1.2"), None, days, ("R_DEFAULT",))
    with localcontext() as context:
        context.prec = 34

        def squared_deviations(closes: Mapping[date, Decimal]) -> Decimal:
            values = tuple(closes[day] for day in days)
            if any(not value.is_finite() or value <= 0 for value in values):
                raise ValueError("Daily close must be a positive finite observation")
            returns = tuple((after / before).ln() for before, after in pairwise(values))
            mean = sum(returns, Decimal(0)) / len(returns)
            return sum(((value - mean) ** 2 for value in returns), Decimal(0))

        denominator = squared_deviations(nifty_closes)
        if denominator == 0:
            raise ValueError("D02_UNRESOLVED_ZERO_NIFTY_VOLATILITY")
        raw = (squared_deviations(index_closes) / denominator).sqrt()
        return RelativeVolatility(min(Decimal("1.6"), max(Decimal("0.8"), raw)), raw, days)


def relative_volatility_partner(
    index_closes: Mapping[date, Decimal],
    nifty_closes: Mapping[date, Decimal],
    *,
    as_of: date,
) -> RelativeVolatility:
    """Partner decision D02 (2026-12-05), explicit opt-in.

    20 log returns from the 21 most recent dates before ``as_of`` on which both
    indices have a close; sample standard deviation (n-1) each; R = sd(index) /
    sd(NIFTY) clipped to [0.8, 1.6]. Not computable (fewer than 21 aligned closes
    or zero NIFTY sd) -> R = 1.2 with flag ``R_DEFAULT``.
    """
    aligned = sorted(day for day in index_closes if day < as_of and day in nifty_closes)
    days = tuple(aligned[-(PARTNER_RETURN_COUNT + 1) :])
    if len(days) != PARTNER_RETURN_COUNT + 1:
        return RelativeVolatility(Decimal("1.2"), None, days, ("R_DEFAULT",))
    with localcontext() as context:
        context.prec = 34

        def sample_variance(closes: Mapping[date, Decimal]) -> Decimal:
            values = tuple(closes[day] for day in days)
            if any(not value.is_finite() or value <= 0 for value in values):
                raise ValueError("Daily close must be a positive finite observation")
            returns = tuple((after / before).ln() for before, after in pairwise(values))
            mean = sum(returns, Decimal(0)) / len(returns)
            squares = sum(((value - mean) ** 2 for value in returns), Decimal(0))
            return squares / (len(returns) - 1)

        denominator = sample_variance(nifty_closes)
        if denominator == 0:
            return RelativeVolatility(Decimal("1.2"), None, days, ("R_DEFAULT",))
        raw = (sample_variance(index_closes) / denominator).sqrt()
        return RelativeVolatility(min(Decimal("1.6"), max(Decimal("0.8"), raw)), raw, days)
