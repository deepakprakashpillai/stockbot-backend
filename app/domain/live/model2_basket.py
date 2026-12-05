"""Pure Model 2 paper quote qualification and delayed basket pricing."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.quality import BookQuality, book_quality
from app.domain.live.quotes import QuoteField, QuoteView
from app.domain.model2.models import Side
from app.domain.model2.pricing import adverse_fill

_FIELDS = (QuoteField.BID_PRICE, QuoteField.ASK_PRICE, QuoteField.BID_UNITS, QuoteField.ASK_UNITS)
_ORDER_DELAY = timedelta(seconds=1)
_FEED_MAX_SILENCE = timedelta(seconds=2)


@dataclass(frozen=True, slots=True)
class BasketLeg:
    key: str
    side: Side
    units: int
    tick: Decimal


@dataclass(frozen=True, slots=True)
class BookReading:
    price: Decimal
    input_sequence: int
    received_at: datetime


@dataclass(frozen=True, slots=True)
class BasketCheck:
    basket: "Model2Basket"
    cut: InputEnvelope
    readings: tuple[BookReading, ...]

    @property
    def recheck_due_at(self) -> datetime:
        return self.cut.available_at + _ORDER_DELAY


@dataclass(frozen=True, slots=True)
class PaperLegPrice:
    leg: BasketLeg
    initial: BookReading
    recheck: BookReading
    price: Decimal
    comparison_price: Decimal


@dataclass(frozen=True, slots=True)
class Model2Basket:
    legs: tuple[BasketLeg, ...]
    activation: InputEnvelope
    max_quote_age: timedelta
    entry_deadline: datetime | None = None

    def __post_init__(self) -> None:
        if (
            len(self.legs) != 4
            or len({leg.key for leg in self.legs}) != 4
            or len({leg.units for leg in self.legs}) != 1
            or sum(leg.side == Side.BUY for leg in self.legs) != 2
            or any(
                not isinstance(leg.side, Side)
                or type(leg.units) is not int
                or leg.units <= 0
                or not leg.tick.is_finite()
                or leg.tick <= 0
                for leg in self.legs
            )
            or self.activation.kind != InputKind.INTENT_ACTIVATION
            or self.activation.origin != InputOrigin.SYSTEM
            or self.max_quote_age <= timedelta(0)
            or (
                self.entry_deadline is not None
                and (
                    self.entry_deadline.utcoffset() is None
                    or self.entry_deadline <= self.activation.available_at
                )
            )
        ):
            raise ValueError("Invalid Model 2 basket configuration")

    def check(
        self,
        cut: InputEnvelope,
        books: Mapping[str, QuoteView],
        last_update: InputEnvelope,
        *,
        session_ready: bool,
    ) -> BasketCheck | None:
        """Evaluate views rebuilt from committed updates in this connection only."""
        if (
            not session_ready
            or not self._same_connection(cut)
            or not self._same_connection(last_update)
            or cut.sequence <= self.activation.sequence
            or cut.available_at < self.activation.available_at
            or (self.entry_deadline is not None and cut.available_at >= self.entry_deadline)
            or last_update.kind != InputKind.QUOTE_PATCH
            or last_update.origin != InputOrigin.WS_UPDATE
            or last_update.instrument_key is None
            or last_update.sequence > cut.sequence
            or last_update.available_at > cut.available_at
            or not timedelta(0) <= cut.available_at - last_update.received_at <= _FEED_MAX_SILENCE
        ):
            return None

        readings = []
        for leg in self.legs:
            reading = qualify_book(leg, books.get(leg.key), cut, self.max_quote_age)
            if reading is None:
                return None
            readings.append(reading)
        return BasketCheck(self, cut, tuple(readings))

    def price(self, initial: BasketCheck, recheck: BasketCheck) -> tuple[PaperLegPrice, ...]:
        """Price two qualifying cuts from this basket without mutating the ledger."""
        if (
            initial.basket != self
            or recheck.basket != self
            or not self.activation.sequence < initial.cut.sequence < recheck.cut.sequence
            or recheck.cut.available_at < initial.recheck_due_at
            or (self.entry_deadline is not None and recheck.cut.available_at >= self.entry_deadline)
        ):
            return ()
        prices = []
        for leg, before, after in zip(self.legs, initial.readings, recheck.readings, strict=True):
            worse = max if leg.side == Side.BUY else min
            reference = worse(before.price, after.price)
            prices.append(
                PaperLegPrice(
                    leg,
                    before,
                    after,
                    adverse_fill(reference, leg.tick, leg.side, Decimal(0)),
                    adverse_fill(reference, leg.tick, leg.side, Decimal(2)),
                )
            )
        return tuple(prices)

    def _same_connection(self, cut: InputEnvelope) -> bool:
        return (
            cut.stream_id == self.activation.stream_id
            and cut.runtime_epoch == self.activation.runtime_epoch
            and cut.connection_generation == self.activation.connection_generation
        )


def qualify_book(
    leg: BasketLeg, book: QuoteView | None, cut: InputEnvelope, max_quote_age: timedelta
) -> BookReading | None:
    """Read the execution side of one complete, fresh WebSocket book."""
    if book is None or book.instrument_key != leg.key or book.sequence > cut.sequence:
        return None
    if book_quality(book.fields) != BookQuality.READY:
        return None
    bid, ask, bid_units, ask_units = (book.fields[name] for name in _FIELDS)
    # Depth fields describe a single book observation. A last-trade-only
    # patch can advance the view, but cannot refresh the book.
    if (
        any(
            item.origin != InputOrigin.WS_UPDATE
            or item.sequence != bid.sequence
            or item.received_at != bid.received_at
            for item in (bid, ask, bid_units, ask_units)
        )
        or not timedelta(0) <= cut.available_at - bid.received_at <= max_quote_age
    ):
        return None
    price, depth = (ask, ask_units) if leg.side == Side.BUY else (bid, bid_units)
    if not isinstance(price.value, Decimal) or type(depth.value) is not int:
        return None
    if depth.value < leg.units:
        return None
    return BookReading(price.value, price.sequence, price.received_at)
