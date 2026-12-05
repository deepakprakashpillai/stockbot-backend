"""Validate selected option metadata and decode documented timestamp units."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, DecimalException, localcontext
from itertools import islice
from typing import Any
from zoneinfo import ZoneInfo

from app.domain.live.metadata import InstrumentRequirement
from app.domain.live.values import canonical_hash, canonical_json
from app.infrastructure.live.upstox.rest import UpstoxMarketData, UpstoxMarketDataError

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_EXCHANGE_ZONE = ZoneInfo("Asia/Kolkata")


def utc_from_milliseconds(value: object) -> datetime:
    if type(value) is not int or not 1_000_000_000_000 <= value < 10_000_000_000_000:
        raise UpstoxMarketDataError("Invalid Upstox epoch-millisecond timestamp")
    return _EPOCH + timedelta(milliseconds=value)


@dataclass(frozen=True, slots=True)
class DatedInstrument:
    requirement: InstrumentRequirement
    session_date: date
    fetched_at: datetime
    segment: str
    lot_size: int | None
    tick_size: Decimal | None
    raw_json: bytes
    source: str = "instrument-search-v2"


def select_dated_instrument(
    rows: list[Any],
    requirement: InstrumentRequirement,
    *,
    session_date: date,
    fetched_at: datetime,
    observed_at: datetime,
    max_age: timedelta,
) -> DatedInstrument:
    if (
        max_age <= timedelta(0)
        or fetched_at.utcoffset() is None
        or observed_at.utcoffset() is None
        or not timedelta(0) <= observed_at - fetched_at <= max_age
        or observed_at.astimezone(_EXCHANGE_ZONE).date() != session_date
        or fetched_at.astimezone(_EXCHANGE_ZONE).date() != session_date
    ):
        raise UpstoxMarketDataError("Instrument master is stale or has no applicable session")
    if len(rows) > 30:
        raise UpstoxMarketDataError("Instrument master result exceeded the search page limit")
    matches = list(
        islice(
            (
                row
                for row in rows
                if isinstance(row, Mapping) and row.get("instrument_key") == requirement.key
            ),
            2,
        )
    )
    if len(matches) != 1:
        raise UpstoxMarketDataError("Instrument master did not uniquely match the selected key")
    row = matches[0]
    segment = requirement.key.partition("|")[0]
    if (
        row.get("instrument_type") != requirement.instrument_type
        or row.get("exchange") != requirement.exchange
        or row.get("segment") != segment
    ):
        raise UpstoxMarketDataError("Instrument master identity differs from the selection")
    lot_size: int | None = None
    tick_size: Decimal | None = None
    if requirement.expiry is not None:
        if requirement.expiry < session_date or row.get("expiry") != requirement.expiry.isoformat():
            raise UpstoxMarketDataError("Selected instrument is expired or has a different expiry")
        if row.get("underlying_key") != requirement.underlying_key:
            raise UpstoxMarketDataError("Instrument master underlying differs from the selection")
        lot, tick, factor = (
            row.get("lot_size"),
            row.get("tick_size"),
            requirement.provider_tick_factor,
        )
        if type(lot) is not int or not 1 <= lot <= 2_147_483_647:
            raise UpstoxMarketDataError("Instrument master lot size must be positive units")
        if type(tick) is int:
            tick = Decimal(tick)
        if not isinstance(tick, Decimal) or not tick.is_finite() or tick <= 0 or factor is None:
            raise UpstoxMarketDataError("Instrument master has no qualified tick size")
        try:
            with localcontext() as context:
                context.prec = max(28, len(tick.as_tuple().digits) + len(factor.as_tuple().digits))
                tick_size = tick * factor
                valid_tick = Decimal("1e-10") <= tick_size < Decimal(
                    "1e18"
                ) and tick_size == tick_size.quantize(Decimal("1e-10"))
        except DecimalException:
            valid_tick = False
        if not valid_tick:
            raise UpstoxMarketDataError("Normalized instrument tick exceeds database precision")
        lot_size = lot
    try:
        raw_json = canonical_json(row)
    except ValueError:
        raise UpstoxMarketDataError("Instrument master has invalid values") from None
    return DatedInstrument(
        requirement, session_date, fetched_at, segment, lot_size, tick_size, raw_json
    )


async def fetch_instrument_master(
    market: UpstoxMarketData,
    requirements: tuple[InstrumentRequirement, ...],
    *,
    cap: int,
    session_date: date,
    max_age: timedelta,
) -> tuple[DatedInstrument, ...]:
    if not 1 <= len(requirements) <= cap <= 32 or len({item.key for item in requirements}) != len(
        requirements
    ):
        raise ValueError("Instrument master requires a bounded set of unique provider keys")
    snapshots = []
    for item in requirements:
        rows = await market.search_instruments(
            query=item.search_query,
            exchange=item.exchange,
            instrument_type=item.instrument_type,
            expiry=item.expiry,
        )
        fetched_at = datetime.now(UTC)
        snapshots.append(
            select_dated_instrument(
                rows,
                item,
                session_date=session_date,
                fetched_at=fetched_at,
                observed_at=fetched_at,
                max_age=max_age,
            )
        )
    return tuple(snapshots)


@dataclass(frozen=True, slots=True)
class OptionContractSnapshot:
    instrument_key: str
    expiry: date
    instrument_type: str
    lot_size: int
    raw_tick_size: Decimal
    fetched_at: datetime
    raw_hash: str


def option_snapshot(
    row: Mapping[str, Any],
    *,
    instrument_key: str,
    underlying_key: str,
    session_date: date,
    expiry: date,
    fetched_at: datetime,
    observed_at: datetime,
    max_age: timedelta,
) -> OptionContractSnapshot:
    if (
        fetched_at.utcoffset() is None
        or observed_at.utcoffset() is None
        or max_age <= timedelta(0)
        or not timedelta(0) <= observed_at - fetched_at <= max_age
        or observed_at.astimezone(_EXCHANGE_ZONE).date() != session_date
    ):
        raise UpstoxMarketDataError("Option metadata is stale or has no applicable session")
    if (
        row.get("instrument_key") != instrument_key
        or row.get("underlying_key") != underlying_key
        or row.get("expiry") != expiry.isoformat()
        or expiry < session_date
        or row.get("segment") != instrument_key.partition("|")[0]
        or (kind := row.get("instrument_type")) not in ("CE", "PE")
    ):
        raise UpstoxMarketDataError("Option metadata does not match the selected contract")
    lot, tick = row.get("lot_size"), row.get("tick_size")
    if type(lot) is not int or lot <= 0:
        raise UpstoxMarketDataError("Option lot size must be positive units")
    if type(tick) is int:
        tick = Decimal(tick)
    if not isinstance(tick, Decimal) or not tick.is_finite() or tick <= 0:
        raise UpstoxMarketDataError("Option tick size must be positive")
    try:
        digest = canonical_hash(row)
    except ValueError:
        raise UpstoxMarketDataError("Invalid option metadata values") from None
    # Retain provider units without assuming a conversion to the quote's currency units.
    return OptionContractSnapshot(instrument_key, expiry, kind, lot, tick, fetched_at, digest)
