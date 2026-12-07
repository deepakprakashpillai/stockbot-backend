"""Read-only daily option preparation with complete contract and calendar evidence."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, DecimalException
from typing import Any

from pydantic import Field

from app.domain.live.metadata import InstrumentRequirement
from app.domain.live.option_calendar import OptionCalendar
from app.domain.live.option_strategy import FrozenModel, OptionIndex
from app.domain.live.values import canonical_hash, canonical_json
from app.domain.model2.calendar import Model2Calendar, Model2Session
from app.domain.model2.market import EXCHANGE_ZONE, Provenance
from app.infrastructure.live.upstox.metadata import (
    DatedInstrument,
    select_dated_instrument,
    utc_from_milliseconds,
)
from app.infrastructure.live.upstox.quote_snapshot import quote_price
from app.infrastructure.live.upstox.rest import UpstoxMarketData

# NSE's regular F&O close moved from 15:30 to 15:40 (3 Aug 2026) and to 15:45
# (7 Dec 2026); the index and expiring index contracts still stop at 15:30. A day
# with the regular open, one of these closes and no special-timing notice is a normal
# session. Saved preparations keep the classification they were made with.
REGULAR_DERIVATIVE_CLOSES = frozenset({time(15, 30), time(15, 40), time(15, 45)})


class OptionMarketProfile(FrozenModel):
    index: OptionIndex
    spot_key: str = Field(min_length=3, max_length=250)
    vix_key: str = Field(min_length=3, max_length=250)
    tick_factor: Decimal = Field(gt=0, allow_inf_nan=False)
    tick_reference: str = Field(min_length=1, max_length=500)

    @property
    def exchange(self) -> str:
        return "BSE" if self.index == OptionIndex.SENSEX else "NSE"

    @property
    def segment(self) -> str:
        return "BFO" if self.index == OptionIndex.SENSEX else "NFO"


@dataclass(frozen=True, slots=True)
class CollectedOptionPreparation:
    profile: OptionMarketProfile
    session_date: date
    fetched_at: datetime
    spot: Decimal
    calendar: OptionCalendar
    instruments: tuple[DatedInstrument, ...]
    timing_evidence: dict[str, Any]
    contracts_hash: str
    previous_close: Decimal | None = None
    quotes_hash: str | None = None


def calendar_body(calendar: OptionCalendar) -> dict[str, Any]:
    core = calendar.calendar
    return {
        "version": core.version,
        "index": calendar.index.value,
        "coverage_start": core.coverage_start.isoformat(),
        "coverage_end": core.coverage_end.isoformat(),
        "sessions": [
            {
                "day": row.session_date.isoformat(),
                "kind": row.kind,
                "open": row.opens_at.isoformat() if row.opens_at else None,
                "close": row.closes_at.isoformat() if row.closes_at else None,
            }
            for row in core.sessions
        ],
        "expiries": [value.isoformat() for value in core.weekly_expiries],
        "monthly_expiries": [value.isoformat() for value in calendar.monthly_expiries],
        "reference": core.provenance.reference,
        "hash": core.provenance.checksum,
        "expiry_reference": core.expiry_reference,
    }


def restore_calendar(body: dict[str, Any]) -> OptionCalendar:
    from typing import Literal, cast

    calendar = Model2Calendar(
        body["version"],
        date.fromisoformat(body["coverage_start"]),
        date.fromisoformat(body["coverage_end"]),
        tuple(
            Model2Session(
                date.fromisoformat(row["day"]),
                cast(Literal["NORMAL", "SPECIAL"], row["kind"]),
                time.fromisoformat(row["open"]) if row["open"] else None,
                time.fromisoformat(row["close"]) if row["close"] else None,
            )
            for row in body["sessions"]
        ),
        tuple(date.fromisoformat(value) for value in body["expiries"]),
        Provenance(body["reference"], body["hash"]),
        body["expiry_reference"],
    )
    return OptionCalendar(
        OptionIndex(body["index"]),
        calendar,
        tuple(date.fromisoformat(value) for value in body["monthly_expiries"]),
    )


async def collect_option_preparation(
    market: UpstoxMarketData,
    profile: OptionMarketProfile,
    *,
    session_date: date,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> CollectedOptionPreparation:
    """Fetch all supplied contracts, retaining the next 45 calendar days of expiries.

    The 45-day lookback supplies the full monthly-hedge boundary and previous
    session. Successful timing/holiday responses are retained for every date;
    neither weekend names nor the last expiry in a partial month are inferred.
    """
    if profile.spot_key == profile.vix_key or any(
        "|" not in key for key in (profile.spot_key, profile.vix_key)
    ):
        raise ValueError("Distinct exact spot and VIX keys are required")
    started = clock()
    if started.utcoffset() is None or started.astimezone(EXCHANGE_ZONE).date() != session_date:
        raise ValueError("Daily preparation must be fetched on its applicable IST date")
    all_rows = await market.option_contracts(profile.spot_key)
    contracts_fetched = clock()
    if not 1 <= len(all_rows) <= 20000:
        raise ValueError("Option catalogue is empty or exceeds the preparation bound")
    rows: list[dict[str, Any]] = []
    classifications: dict[date, bool] = {}
    for row in all_rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid contract catalogue row")
        expiry = date.fromisoformat(row["expiry"])
        if not session_date <= expiry <= session_date + timedelta(days=45):
            continue
        weekly = row.get("weekly")
        if type(weekly) is not bool or (
            expiry in classifications and classifications[expiry] != weekly
        ):
            raise ValueError("Contract expiry classification is missing or inconsistent")
        classifications[expiry] = weekly
        if profile.index == OptionIndex.BANKNIFTY and weekly:
            raise ValueError("Bank Nifty preparation cannot admit weekly options")
        rows.append(row)
    if not rows:
        raise ValueError("No listed expiry is available in the preparation horizon")
    first = session_date - timedelta(days=45)
    last = max(classifications)
    semaphore = asyncio.Semaphore(2)

    async def timing(day: date) -> tuple[date, list[Any], list[Any]]:
        async with semaphore:
            schedule = await market.market_timings(day)
            holidays = await market.market_holidays(day)
            # Bound background preparation request pressure; the client retains
            # its normal timeout, 429 handling and retry budget.
            await asyncio.sleep(0.2)
            return day, schedule, holidays

    evidence = await asyncio.gather(
        *(timing(first + timedelta(days=offset)) for offset in range((last - first).days + 1))
    )
    sessions = []
    raw: dict[str, Any] = {}
    for day, schedule, holidays in evidence:
        raw[day.isoformat()] = {"timings": schedule, "holidays": holidays}
        relevant = [
            row
            for row in schedule
            if isinstance(row, dict) and row.get("exchange") == profile.segment
        ]
        if not relevant:
            continue
        intervals = tuple(
            sorted(
                (
                    utc_from_milliseconds(row["start_time"]).astimezone(EXCHANGE_ZONE),
                    utc_from_milliseconds(row["end_time"]).astimezone(EXCHANGE_ZONE),
                )
                for row in relevant
            )
        )
        if len(set(intervals)) != len(intervals) or any(end <= start for start, end in intervals):
            raise ValueError("Derivative session boundaries are ambiguous")
        opened, closed = intervals[0][0], intervals[-1][1]
        if any(start.date() != day or end.date() != day for start, end in intervals):
            raise ValueError("Derivative session crosses its declared calendar date")
        special_notice = any(
            isinstance(row, dict)
            and row.get("date") == day.isoformat()
            and row.get("holiday_type") in {"SPECIAL_TIMING", "TRADING_HOLIDAY"}
            and any(
                isinstance(item, dict) and item.get("exchange") == profile.segment
                for item in row.get("open_exchanges", [])
            )
            for row in holidays
        )
        normal = (
            len(intervals) == 1
            and opened.time() == time(9, 15)
            and closed.time() in REGULAR_DERIVATIVE_CLOSES
            and not special_notice
        )
        # A normal session is stored with the 15:30 close that still governs the index
        # and expiring index contracts; the provider's later F&O close stays in the raw
        # timing evidence. Other sessions keep the provider's actual times.
        sessions.append(
            Model2Session(day, "NORMAL", time(9, 15), time(15, 30))
            if normal
            else Model2Session(day, "SPECIAL", opened.time(), closed.time())
        )
    calendar = OptionCalendar(
        profile.index,
        Model2Calendar(
            "expanded-upstox-calendar-v1",
            first,
            last,
            tuple(sessions),
            tuple(sorted(classifications)),
            Provenance("Upstox dated market timings and holidays", canonical_hash(raw)),
            "Upstox option contracts actual expiry and weekly flag",
        ),
        tuple(sorted(expiry for expiry, weekly in classifications.items() if not weekly)),
    )
    snapshots = []
    for row in rows:
        requirement = InstrumentRequirement(
            row["instrument_key"],
            row["instrument_key"].partition("|")[2],
            profile.exchange,
            row["instrument_type"],
            "option",
            date.fromisoformat(row["expiry"]),
            profile.spot_key,
            profile.tick_factor,
        )
        now = clock()
        snapshot = select_dated_instrument(
            [row],
            requirement,
            session_date=session_date,
            fetched_at=contracts_fetched,
            observed_at=now,
            max_age=timedelta(days=1),
        )
        snapshots.append(replace(snapshot, source="option-contracts-v2"))
    for key, exchange, role in (
        (profile.spot_key, profile.exchange, "spot"),
        (profile.vix_key, "NSE", "vix"),
    ):
        requirement = InstrumentRequirement(key, key.partition("|")[2], exchange, "INDEX", role)
        found = await market.search_instruments(
            query=requirement.search_query, exchange=exchange, instrument_type="INDEX"
        )
        now = clock()
        snapshots.append(
            select_dated_instrument(
                found,
                requirement,
                session_date=session_date,
                fetched_at=now,
                observed_at=now,
                max_age=timedelta(days=1),
            )
        )
    quotes = await market.full_quotes((profile.spot_key, profile.vix_key))
    spot = quote_price(quotes, profile.spot_key)
    quote_price(quotes, profile.vix_key)
    previous_close = None
    for quote in quotes.values():
        if isinstance(quote, dict) and quote.get("instrument_token") == profile.spot_key:
            ohlc = quote.get("ohlc")
            if isinstance(ohlc, dict) and ohlc.get("close") is not None:
                try:
                    value = Decimal(str(ohlc["close"]))
                    if value.is_finite() and value > 0:
                        previous_close = value
                except DecimalException:
                    pass
    fetched = clock()
    if fetched.astimezone(EXCHANGE_ZONE).date() != session_date:
        raise ValueError("Preparation crossed into a new IST session date")
    today = calendar.calendar.session(session_date)
    if (
        today is None
        or today.closes_at is None
        or fetched.astimezone(EXCHANGE_ZONE).time() >= today.closes_at
    ):
        previous_close = None
    # Canonical encoding also rejects unexpected floats/NaN in retained evidence.
    canonical_json(raw)
    return CollectedOptionPreparation(
        profile,
        session_date,
        fetched,
        spot,
        calendar,
        tuple(snapshots),
        raw,
        canonical_hash(all_rows),
        previous_close,
        canonical_hash(quotes),
    )
