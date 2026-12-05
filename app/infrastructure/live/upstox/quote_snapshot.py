"""Normalize the documented V2 REST quote shape for independent comparison."""

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputOrigin
from app.domain.live.quotes import QuoteField, QuotePatch, QuoteValue
from app.infrastructure.live.upstox.metadata import utc_from_milliseconds
from app.infrastructure.live.upstox.rest import UpstoxMarketDataError


def _price(value: Any) -> Decimal | None:
    if value is None:
        return None
    if not (type(value) is int or isinstance(value, Decimal)):
        raise UpstoxMarketDataError("Invalid Upstox REST quote price")
    return Decimal(value)


def rest_quote_patch(
    row: Mapping[str, Any], *, instrument_key: str, received_at: datetime
) -> QuotePatch:
    if row.get("instrument_token") != instrument_key:
        raise UpstoxMarketDataError("Upstox REST quote instrument does not match")
    fields: dict[QuoteField, QuoteValue] = {}
    times: dict[QuoteField, datetime] = {}
    if "last_price" in row:
        fields[QuoteField.LAST_PRICE] = _price(row["last_price"])
    if "last_trade_time" in row:
        raw = row["last_trade_time"]
        if isinstance(raw, str) and 1 <= len(raw) <= 13 and raw.isascii() and raw.isdecimal():
            raw = int(raw)
        trade_at = None if raw in (None, 0) else utc_from_milliseconds(raw)
        fields[QuoteField.LAST_TRADE_TIME] = trade_at
        if trade_at is not None and QuoteField.LAST_PRICE in fields:
            times[QuoteField.LAST_PRICE] = trade_at
    if "volume" in row:
        fields[QuoteField.VOLUME] = row["volume"]
    if "oi" in row:
        fields[QuoteField.OPEN_INTEREST] = _price(row["oi"])
    depth = row.get("depth")
    if depth is not None:
        if not isinstance(depth, Mapping):
            raise UpstoxMarketDataError("Invalid Upstox REST depth")
        for side, price, units in (
            ("buy", QuoteField.BID_PRICE, QuoteField.BID_UNITS),
            ("sell", QuoteField.ASK_PRICE, QuoteField.ASK_UNITS),
        ):
            levels = depth.get(side, [])
            if not isinstance(levels, list) or (levels and not isinstance(levels[0], Mapping)):
                raise UpstoxMarketDataError("Invalid Upstox REST depth levels")
            best = levels[0] if levels else {}
            fields[price] = _price(best.get("price"))
            fields[units] = best.get("quantity")
    try:
        return QuotePatch(instrument_key, received_at, InputOrigin.REST_SNAPSHOT, fields, times)
    except LiveDomainError:
        raise UpstoxMarketDataError("Upstox REST response has an invalid quote value") from None


def quote_price(quotes: dict[str, Any], key: str) -> Decimal:
    found = [
        row
        for row in quotes.values()
        if isinstance(row, dict) and row.get("instrument_token") == key
    ]
    if len(found) != 1:
        raise ValueError("Missing or ambiguous exact instrument quote")
    price = Decimal(str(found[0].get("last_price")))
    if not price.is_finite() or price <= 0:
        raise ValueError("Index quote must be finite and positive")
    return price
