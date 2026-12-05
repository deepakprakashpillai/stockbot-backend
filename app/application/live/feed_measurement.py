"""Aggregate top-of-book diagnostics without creating paper-trial evidence."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from math import ceil
from statistics import median
from typing import Any

from app.domain.live.events import InputOrigin
from app.domain.live.quality import BookQuality, book_quality
from app.domain.live.quotes import QuoteField, QuotePatch, QuoteView
from app.domain.model2.models import Side

MAX_BOOK_OBSERVATIONS = 50_000
_MINUTE_NS = 60_000_000_000
_SECOND_NS = 1_000_000_000
_BOOK_FIELDS = {
    QuoteField.BID_PRICE,
    QuoteField.ASK_PRICE,
    QuoteField.BID_UNITS,
    QuoteField.ASK_UNITS,
}


@dataclass(frozen=True, slots=True)
class BasketObservationMarker:
    at: datetime
    closing: bool


def require_marker_coverage(
    markers: tuple[BasketObservationMarker, ...], starts_at: datetime, duration: float
) -> None:
    ends_at = starts_at + timedelta(seconds=duration)
    outside = [marker.at.isoformat() for marker in markers if not starts_at <= marker.at < ends_at]
    if outside:
        raise ValueError(
            f"Requested markers outside the capture window "
            f"({starts_at.isoformat()} to {ends_at.isoformat()}): {', '.join(outside)}"
        )


@dataclass(slots=True)
class BasketReadinessMeasurement:
    """Find the first eligible packet after a clock marker for a pinned observation basket."""

    legs: Mapping[str, tuple[Side, int]]
    markers: tuple[BasketObservationMarker, ...]
    started_at: datetime
    started_ns: int
    market_open: bool = True  # The Model 2 command checks REST status before subscribing.
    books: dict[str, tuple[QuoteView, int]] = field(default_factory=dict)
    results: dict[BasketObservationMarker, int] = field(default_factory=dict)

    def _marker_ns(self, marker: BasketObservationMarker) -> int:
        return self.started_ns + ((marker.at - self.started_at) // timedelta(microseconds=1)) * 1000

    def observe(
        self, quotes: tuple[QuotePatch, ...], received_ns: int, market_status: str | None
    ) -> None:
        if market_status is not None:
            self.market_open = market_status == "NORMAL_OPEN"
            if not self.market_open:
                self.books.clear()
        if not self.market_open:
            return
        live = False
        for patch in quotes:
            if patch.origin != InputOrigin.WS_UPDATE or patch.instrument_key not in self.legs:
                continue
            live = True
            if _BOOK_FIELDS.intersection(patch.fields):
                view = QuoteView(patch.instrument_key).apply(patch, 1)
                self.books[patch.instrument_key] = (view, received_ns)
        if not live or len(self.books) != len(self.legs):
            return
        for marker in self.markers:
            elapsed = received_ns - self._marker_ns(marker)
            if (
                marker not in self.results
                and marker.at >= self.started_at
                and elapsed >= 0
                and self._qualifies(received_ns, closing=marker.closing)
            ):
                self.results[marker] = elapsed

    def _qualifies(self, received_ns: int, *, closing: bool) -> bool:
        for key, (entry_side, lot) in self.legs.items():
            view, last_ns = self.books[key]
            if (
                received_ns - last_ns > 30 * _SECOND_NS
                or book_quality(view.fields) != BookQuality.READY
            ):
                return False
            ask = (entry_side == Side.BUY) != closing
            depth = view.fields[QuoteField.ASK_UNITS if ask else QuoteField.BID_UNITS].value
            if type(depth) is not int or depth < lot:
                return False
        return True

    def report(self, ended_ns: int) -> list[dict[str, Any]]:
        rows = []
        for marker in self.markers:
            delay = self.results.get(marker)
            in_capture = self.started_ns <= self._marker_ns(marker) < ended_ns
            rows.append(
                {
                    "at": marker.at.isoformat(),
                    "side": "EXIT" if marker.closing else "ENTRY",
                    "status": (
                        "OBSERVED"
                        if delay is not None
                        else "NO_QUALIFYING_PACKET"
                        if in_capture
                        else "OUTSIDE_CAPTURE"
                    ),
                    "marker_to_basket_seconds": delay / _SECOND_NS if delay is not None else None,
                }
            )
        return rows


@dataclass(slots=True)
class LegBookMeasurement:
    start_ns: int
    per_minute: dict[int, int] = field(default_factory=dict)
    last_ns: int | None = None
    gaps_seconds: list[float] = field(default_factory=list)
    spreads_points: list[Decimal] = field(default_factory=list)
    spreads_percent: list[Decimal] = field(default_factory=list)
    bid_quantities: list[int] = field(default_factory=list)
    ask_quantities: list[int] = field(default_factory=list)
    observations: int = 0

    def observe(self, patch: QuotePatch, received_ns: int) -> None:
        fields = patch.fields
        if patch.origin != InputOrigin.WS_UPDATE or (
            QuoteField.BID_PRICE not in fields and QuoteField.ASK_PRICE not in fields
        ):
            return
        if self.observations == MAX_BOOK_OBSERVATIONS:
            raise ValueError("Book observation budget exceeded")
        previous = self.last_ns if self.last_ns is not None else self.start_ns
        if received_ns < previous:
            raise ValueError("Book observations arrived out of order")
        if self.last_ns is not None:
            self.gaps_seconds.append((received_ns - self.last_ns) / 1_000_000_000)
        self.last_ns = received_ns
        self.observations += 1
        minute = (received_ns - self.start_ns) // _MINUTE_NS
        self.per_minute[minute] = self.per_minute.get(minute, 0) + 1

        bid, ask = fields.get(QuoteField.BID_PRICE), fields.get(QuoteField.ASK_PRICE)
        if isinstance(bid, Decimal) and isinstance(ask, Decimal) and 0 < bid <= ask:
            spread = ask - bid
            self.spreads_points.append(spread)
            self.spreads_percent.append(spread * 200 / (bid + ask))
        bid_units, ask_units = fields.get(QuoteField.BID_UNITS), fields.get(QuoteField.ASK_UNITS)
        if isinstance(bid_units, int):
            self.bid_quantities.append(bid_units)
        if isinstance(ask_units, int):
            self.ask_quantities.append(ask_units)

    def report(self, elapsed_seconds: float) -> dict[str, Any]:
        minutes = max(ceil(elapsed_seconds / 60), max(self.per_minute, default=-1) + 1)
        return {
            "book_updates": self.observations,
            "updates_per_minute": [self.per_minute.get(minute, 0) for minute in range(minutes)],
            "gap_seconds": {
                "median": median(self.gaps_seconds) if self.gaps_seconds else None,
                "longest": max(self.gaps_seconds, default=None),
            },
            "valid_two_sided_prices": len(self.spreads_points),
            "spread_points": _summary(self.spreads_points),
            "spread_percent_of_mid": _summary(self.spreads_percent),
            "bid_quantity": _summary(self.bid_quantities),
            "ask_quantity": _summary(self.ask_quantities),
        }


def _summary[Number: (Decimal, int)](values: list[Number]) -> dict[str, str] | None:
    if not values:
        return None
    return {"min": str(min(values)), "median": str(median(values)), "max": str(max(values))}
