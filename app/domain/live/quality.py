"""Conservative readiness for observed quote fields and exchange sessions."""

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from app.domain.live.quotes import QuoteField, QuoteObservation


class BookQuality(StrEnum):
    READY = "READY"
    UNAVAILABLE = "BOOK_UNAVAILABLE"
    UNQUOTABLE = "BOOK_UNQUOTABLE"
    CROSSED = "BOOK_CROSSED"


def book_quality(fields: Mapping[QuoteField, QuoteObservation]) -> BookQuality:
    names = (QuoteField.BID_PRICE, QuoteField.ASK_PRICE, QuoteField.BID_UNITS, QuoteField.ASK_UNITS)
    try:
        bid, ask, bid_units, ask_units = (fields[name].value for name in names)
    except KeyError:
        return BookQuality.UNAVAILABLE
    if not (
        isinstance(bid, Decimal)
        and isinstance(ask, Decimal)
        and type(bid_units) is int
        and type(ask_units) is int
    ):
        return BookQuality.UNAVAILABLE
    if bid <= 0 or ask <= 0 or bid_units <= 0 or ask_units <= 0:
        return BookQuality.UNQUOTABLE
    return BookQuality.CROSSED if bid > ask else BookQuality.READY


def session_is_open(
    received_at: datetime,
    *,
    exchange_open: bool | None,
    qualified_window: tuple[datetime, datetime] | None,
) -> bool:
    """Require explicit exchange status and a qualified, applicable calendar window."""
    if exchange_open is not True or qualified_window is None:
        return False
    opens_at, closes_at = qualified_window
    if any(
        moment.tzinfo is None or moment.utcoffset() is None
        for moment in (received_at, opens_at, closes_at)
    ):
        return False
    return opens_at <= received_at < closes_at
