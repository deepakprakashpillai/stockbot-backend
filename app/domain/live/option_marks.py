"""Fresh basket trigger marks; available size affects filling, not a latched stop."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, DecimalException
from typing import Any, Final, Literal

from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.model2_basket import BasketLeg, qualify_book
from app.domain.live.option_strategy import FrozenModel, OptionBasket
from app.domain.live.quotes import QuoteView
from app.domain.model2.models import Side


@dataclass(frozen=True, slots=True)
class BasketMark:
    mid_points: Decimal
    executable_points: Decimal
    evidence: tuple[int, ...]


def basket_mark(
    basket: OptionBasket,
    cut: InputEnvelope,
    books: Mapping[str, QuoteView],
    last_update: InputEnvelope | None,
    *,
    max_age: timedelta,
) -> BasketMark | None:
    """Fresh mark, or None unless every leg has a complete two-sided quote.

    ``qualify_book`` rejects a leg whose bid or ask is missing, non-positive or
    crossed, so a one-sided leg yields no mark (D01: skip, never fire).
    """
    if (
        cut.kind == InputKind.GAP
        or last_update is None
        or last_update.kind != InputKind.QUOTE_PATCH
        or last_update.origin != InputOrigin.WS_UPDATE
        or last_update.stream_id != cut.stream_id
        or last_update.runtime_epoch != cut.runtime_epoch
        or last_update.connection_generation != cut.connection_generation
        or last_update.sequence > cut.sequence
        or last_update.available_at > cut.available_at
        or not timedelta(0) <= cut.available_at - last_update.received_at <= timedelta(seconds=2)
    ):
        return None
    mid, executable, evidence = Decimal(0), Decimal(0), []
    for leg in basket.legs:
        bid = qualify_book(
            BasketLeg(leg.key, Side.SELL, 1, leg.tick_size), books.get(leg.key), cut, max_age
        )
        ask = qualify_book(
            BasketLeg(leg.key, Side.BUY, 1, leg.tick_size), books.get(leg.key), cut, max_age
        )
        if bid is None or ask is None:
            return None
        mid += (bid.price + ask.price) / 2 * (1 if leg.side == "SELL" else -1)
        executable += ask.price if leg.side == "SELL" else -bid.price
        evidence.append(bid.input_sequence)
    return BasketMark(mid, executable, tuple(evidence))


STOP_SHADOW_TAG: Final = "STOP_SHADOW_BIDASK"


class StopShadow(FrozenModel):
    """D01 shadow: executable (ask/bid) closing cost; it never triggers an exit."""

    tag: Literal["STOP_SHADOW_BIDASK"] = STOP_SHADOW_TAG
    evaluated_updates: int = 0
    last_sequence: int | None = None
    last_mid_points: Decimal | None = None
    last_executable_points: Decimal | None = None
    first_fire_at: datetime | None = None
    first_fire_sequence: int | None = None
    first_fire_points: Decimal | None = None


class StopReading(FrozenModel):
    credit_points: Decimal
    mid_points: Decimal
    executable_points: Decimal
    evidence: tuple[int, ...]

    @property
    def fires_on_mid(self) -> bool:
        return self.mid_points >= self.credit_points * 2

    @property
    def shadow_fires(self) -> bool:
        return self.executable_points >= self.credit_points * 2


def stop_reading(context: Mapping[str, Any], sequence: int) -> StopReading | None:
    """D01: a stop is evaluated only on a fresh mark built from two-sided quotes."""
    if context.get("mark_ready") is not True or context.get("mark_sequence") != sequence:
        return None
    raw = (
        context.get("entry_credit_points"),
        context.get("closing_mid_points"),
        context.get("closing_executable_points"),
    )
    if any(value is None for value in raw):
        return None
    try:
        credit, mid, executable = (Decimal(str(value)) for value in raw)
    except DecimalException:
        return None
    if not all(value.is_finite() for value in (credit, mid, executable)) or credit <= 0:
        raise ValueError("Stop evaluation requires finite qualified basket prices")
    return StopReading(
        credit_points=credit,
        mid_points=mid,
        executable_points=executable,
        evidence=tuple(context.get("mark_evidence", ())),
    )


def observe_shadow(
    shadow: StopShadow, reading: StopReading, *, sequence: int, at: datetime
) -> tuple[StopShadow, bool]:
    """Record one evaluated update; the bool is true on the first would-fire update."""
    first = shadow.first_fire_at is None and reading.shadow_fires
    update: dict[str, object] = {
        "evaluated_updates": shadow.evaluated_updates + 1,
        "last_sequence": sequence,
        "last_mid_points": reading.mid_points,
        "last_executable_points": reading.executable_points,
    }
    if first:
        update.update(
            first_fire_at=at,
            first_fire_sequence=sequence,
            first_fire_points=reading.executable_points,
        )
    return shadow.model_copy(update=update), first
