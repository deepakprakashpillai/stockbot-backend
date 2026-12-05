"""Measure Model 2 quote readiness from a strategy decision in recorded data."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal

from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.model2_basket import BasketLeg, Model2Basket
from app.domain.live.quality import session_is_open
from app.domain.live.quotes import QuoteField, QuotePatch, QuoteView


@dataclass(frozen=True, slots=True)
class SignalBasketMeasurement:
    status: str
    signal_sequence: int
    qualifying_sequence: int | None = None
    elapsed: timedelta | None = None


def measure_signal_to_basket(
    signal: InputEnvelope,
    legs: tuple[BasketLeg, ...],
    events: Iterable[InputEnvelope],
    *,
    quote_age: timedelta,
    market_window: tuple[datetime, datetime],
    segment: str,
    entry_deadline: datetime | None,
) -> SignalBasketMeasurement:
    """Read one journal prefix and return the first qualifying cut after the signal."""
    # A diagnostic anchor reuses the qualification rules without staging an intent.
    anchor = replace(signal, kind=InputKind.INTENT_ACTIVATION, origin=InputOrigin.SYSTEM)
    basket = Model2Basket(legs, anchor, quote_age, entry_deadline)
    keys = {leg.key for leg in legs}
    books: dict[str, QuoteView] = {}
    last_update = None
    market_open = False
    previous = 0
    for cut in events:
        if cut.sequence <= previous or (cut.stream_id, cut.runtime_epoch) != (
            signal.stream_id,
            signal.runtime_epoch,
        ):
            raise LiveDomainError("Signal measurement requires one ordered journal stream")
        previous = cut.sequence
        if cut.connection_generation != signal.connection_generation or cut.kind == InputKind.GAP:
            if cut.sequence > signal.sequence:
                return SignalBasketMeasurement("INTERRUPTED", signal.sequence)
            books.clear()
            last_update = None
            market_open = False
            continue
        if entry_deadline is not None and cut.available_at >= entry_deadline:
            break
        if cut.kind == InputKind.MARKET_STATUS and cut.origin == InputOrigin.WS_UPDATE:
            statuses = cut.payload.get("segment_status")
            if isinstance(statuses, Mapping) and segment in statuses:
                market_open = statuses[segment] == "NORMAL_OPEN"
                if not market_open:
                    books.clear()
                    last_update = None
        elif cut.kind == InputKind.QUOTE_PATCH and cut.origin == InputOrigin.WS_UPDATE:
            last_update = cut
            if cut.instrument_key in keys:
                _observe_book(cut, books)
        if last_update is None:
            continue
        ready = session_is_open(
            cut.available_at, exchange_open=market_open, qualified_window=market_window
        )
        if basket.check(cut, books, last_update, session_ready=ready) is not None:
            return SignalBasketMeasurement(
                "OBSERVED", signal.sequence, cut.sequence, cut.available_at - signal.available_at
            )
    return SignalBasketMeasurement("NO_QUALIFYING_BASKET", signal.sequence)


def _observe_book(cut: InputEnvelope, books: dict[str, QuoteView]) -> None:
    key = cut.instrument_key
    fields = cut.payload.get("fields")
    if key is None or not isinstance(fields, Mapping):
        raise LiveDomainError("Signal measurement requires committed quote fields")
    prices = (QuoteField.BID_PRICE, QuoteField.ASK_PRICE)
    depths = (QuoteField.BID_UNITS, QuoteField.ASK_UNITS)
    if not any(name in fields for name in (*prices, *depths)):
        return
    values = {
        name: Decimal(fields[name])
        if name in prices and fields.get(name) is not None
        else fields.get(name)
        for name in (*prices, *depths)
    }
    books[key] = QuoteView(key).apply(
        QuotePatch(key, cut.received_at, cut.origin, values), cut.sequence
    )
