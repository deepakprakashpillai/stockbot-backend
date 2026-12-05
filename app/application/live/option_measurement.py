"""Bounded committed input diagnostics; observed days do not approve a trial policy."""

from collections.abc import Iterable
from datetime import timedelta
from decimal import Decimal
from statistics import median
from typing import Any

from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.quotes import QuoteField, QuotePatch, QuoteView
from app.domain.model2.market import EXCHANGE_ZONE

MAX_MEASUREMENT_ROWS = 50_000


def measure_inputs(events: Iterable[InputEnvelope], keys: set[str]) -> dict[str, Any]:
    if len(keys) > 1000:
        raise ValueError("Measurement key bound exceeded")
    views: dict[str, QuoteView] = {}
    books: dict[str, dict[str, Any]] = {}
    days: set[str] = set()
    gaps, count, last_sequence, generation, last_at = [], 0, 0, None, None
    for event in events:
        count += 1
        if count > MAX_MEASUREMENT_ROWS:
            raise ValueError("Measurement exceeds input bound")
        if event.sequence <= last_sequence or (last_at is not None and event.received_at < last_at):
            raise ValueError("Measurement has noncausal inputs")
        last_sequence, last_at = event.sequence, event.received_at
        connection = (event.stream_id, event.connection_generation)
        if connection != generation or event.kind == InputKind.GAP:
            views.clear()
            generation = connection
        if event.kind == InputKind.GAP:
            gaps.append(
                {
                    "sequence": event.sequence,
                    "at": event.available_at,
                    "payload": dict(event.payload),
                }
            )
            continue
        key = event.instrument_key
        if (
            event.kind != InputKind.QUOTE_PATCH
            or event.origin != InputOrigin.WS_UPDATE
            or key not in keys
        ):
            continue
        assert key is not None
        fields = event.payload.get("fields", {})
        values = {
            field: Decimal(fields[field.value])
            if field in {QuoteField.BID_PRICE, QuoteField.ASK_PRICE}
            and fields[field.value] is not None
            else fields[field.value]
            for field in (
                QuoteField.BID_PRICE,
                QuoteField.ASK_PRICE,
                QuoteField.BID_UNITS,
                QuoteField.ASK_UNITS,
            )
            if field.value in fields
        }
        if not values:
            continue
        patch = QuotePatch(key, event.received_at, event.origin, values)
        view = views.get(key, QuoteView(key)).apply(patch, event.sequence)
        views[key] = view
        day = event.received_at.astimezone(EXCHANGE_ZONE).date().isoformat()
        days.add(day)
        row = books.setdefault(
            key,
            {
                "updates": 0,
                "first_at": event.received_at,
                "last_at": None,
                "updates_by_ist_minute": {},
                "gaps_seconds": [],
                "spreads": [],
                "bid_units": [],
                "ask_units": [],
            },
        )
        if row["last_at"] is not None:
            row["gaps_seconds"].append(
                Decimal((event.received_at - row["last_at"]) // timedelta(microseconds=1))
                / 1_000_000
            )
        row["last_at"] = event.received_at
        row["updates"] += 1
        minute = (
            event.received_at.astimezone(EXCHANGE_ZONE).replace(second=0, microsecond=0).isoformat()
        )
        row["updates_by_ist_minute"][minute] = row["updates_by_ist_minute"].get(minute, 0) + 1
        bid, ask = view.fields.get(QuoteField.BID_PRICE), view.fields.get(QuoteField.ASK_PRICE)
        if (
            bid
            and ask
            and all(
                item.value is not None
                and item.received_at >= event.received_at - timedelta(seconds=30)
                for item in (bid, ask)
            )
        ):
            if (
                isinstance(bid.value, Decimal)
                and isinstance(ask.value, Decimal)
                and 0 < bid.value <= ask.value
            ):
                row["spreads"].append(ask.value - bid.value)
        for field, name in (
            (QuoteField.BID_UNITS, "bid_units"),
            (QuoteField.ASK_UNITS, "ask_units"),
        ):
            if field in values and values[field] is not None:
                row[name].append(values[field])

    def summary(values: list[Any]) -> dict[str, Any] | None:
        return (
            {"min": min(values), "median": median(values), "max": max(values)} if values else None
        )

    for row in books.values():
        row["gap_seconds"] = summary(row.pop("gaps_seconds"))
        row["spread_points"] = summary(row.pop("spreads"))
        row["bid_quantity"] = summary(row.pop("bid_units"))
        row["ask_quantity"] = summary(row.pop("ask_units"))
    return {
        "coverage": "OBSERVED_COMMITTED_INPUTS_ONLY",
        "execution_qualification_evaluated": False,
        "policy_acceptance": "PARTNER_REVIEW_REQUIRED",
        "quote_max_age_ms_provisional": 30000,
        "observed_ist_days": sorted(days),
        "observed_day_count": len(days),
        "unobserved_minutes": "NOT_ASSUMED_COVERED",
        "rows_examined": count,
        "scoped_keys": sorted(keys),
        "keys_without_book_updates": sorted(keys - books.keys()),
        "books": books,
        "capture_gaps": gaps,
    }
