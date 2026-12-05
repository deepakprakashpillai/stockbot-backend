"""Partner strike-selection rules (decision D03, 2026-12-05); pure Decimal, no I/O.

These rules are an explicit opt-in. Callers that do not pass
``STRIKE_RULES_PARTNER_2026_12_05`` keep the earlier fail-closed behaviour so that
saved runs and policy hashes stay reproducible.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal
from typing import Any, Literal

from pydantic import model_serializer

from app.domain.live.option_strategy import FrozenModel

STRIKE_RULES_PARTNER_2026_12_05: Literal["PARTNER_2026_12_05"] = "PARTNER_2026_12_05"
StrikeRules = Literal["PARTNER_2026_12_05"]
Side = Literal["CALL", "PUT"]
SKIP_STRIKE = "SKIP_STRIKE"
MAX_SUBSTITUTION_STEPS = 2


def require_strike_rules(rules: str | None) -> bool:
    """True when the partner rules are selected; reject unknown rule versions."""
    if rules is None:
        return False
    if rules != STRIKE_RULES_PARTNER_2026_12_05:
        raise ValueError("Unknown strike rule version")
    return True


@dataclass(frozen=True, slots=True)
class StrikeChoice:
    target: Decimal
    used: Decimal | None
    substituted: bool
    reason: str | None = None


class StrikeSubEvidence(FrozenModel):
    kind: Literal["STRIKE_SUB"] = "STRIKE_SUB"
    leg: str
    target: Decimal
    used: Decimal


class StrikeSubMixin(FrozenModel):
    """Optional STRIKE_SUB evidence; omitted from serialized form when empty."""

    strike_subs: tuple[StrikeSubEvidence, ...] = ()

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> Any:
        data = handler(self)
        if isinstance(data, dict) and not data.get("strike_subs"):
            data.pop("strike_subs", None)
        return data


def strike_sub_evidence(leg: str, choice: StrikeChoice) -> StrikeSubEvidence | None:
    """Evidence for a substituted leg; ``None`` when nothing was substituted/used."""
    if not choice.substituted or choice.used is None:
        return None
    return StrikeSubEvidence(leg=leg, target=choice.target, used=choice.used)


def _check(raw: Decimal, step: Decimal) -> None:
    if not raw.is_finite() or not step.is_finite() or step <= 0:
        raise ValueError("Strike rounding needs a finite value and a positive step")


def round_short_strike(raw: Decimal, step: Decimal, *, side: Side) -> Decimal:
    """Nearest multiple of ``step``; an exact tie goes away from spot (CALL up, PUT down)."""
    _check(raw, step)
    lower = (raw / step).to_integral_value(rounding=ROUND_FLOOR) * step
    remainder = raw - lower
    twice = remainder * 2
    if twice < step:
        return lower
    if twice > step:
        return lower + step
    return lower + step if side == "CALL" else lower


def round_wing_width(
    raw_width: Decimal, *, step: Decimal = Decimal(100), minimum: Decimal
) -> Decimal:
    """Nearest ``step``; an exact tie rounds up; never below ``minimum`` (one strike step)."""
    _check(raw_width, step)
    if not minimum.is_finite() or minimum <= 0:
        raise ValueError("Wing width needs a positive minimum")
    lower = (raw_width / step).to_integral_value(rounding=ROUND_FLOOR) * step
    twice = (raw_width - lower) * 2
    rounded = lower if twice < step else lower + step
    return max(minimum, rounded)


def _guard(target: Decimal, used: Decimal, step: Decimal) -> bool:
    return abs(used - target) <= MAX_SUBSTITUTION_STEPS * step


def substitute_short(
    listed_strikes: Iterable[Decimal], target: Decimal, *, side: Side, step: Decimal
) -> StrikeChoice:
    """Nearest listed strike; two equally near → the one further from spot."""
    _check(target, step)
    strikes = sorted(set(listed_strikes))
    if not strikes:
        return StrikeChoice(target, None, False, SKIP_STRIKE)
    distance = min(abs(value - target) for value in strikes)
    nearest = [value for value in strikes if abs(value - target) == distance]
    used = max(nearest) if side == "CALL" else min(nearest)
    if not _guard(target, used, step):
        return StrikeChoice(target, used, used != target, SKIP_STRIKE)
    return StrikeChoice(target, used, used != target)


def substitute_wing(
    listed_strikes: Iterable[Decimal],
    target: Decimal,
    *,
    short: Decimal,
    side: Side,
    step: Decimal,
) -> StrikeChoice:
    """Nearest listed strike at or beyond ``target`` away from spot; a wing only widens."""
    _check(target, step)
    strikes = sorted(set(listed_strikes))
    if side == "CALL":
        beyond = [value for value in strikes if value >= target]
        used = min(beyond) if beyond else None
    else:
        beyond = [value for value in strikes if value <= target]
        used = max(beyond) if beyond else None
    if used is None:
        return StrikeChoice(target, None, False, SKIP_STRIKE)
    not_beyond = used <= short if side == "CALL" else used >= short
    if not_beyond or not _guard(target, used, step):
        return StrikeChoice(target, used, used != target, SKIP_STRIKE)
    return StrikeChoice(target, used, used != target)
