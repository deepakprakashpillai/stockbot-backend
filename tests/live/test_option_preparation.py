"""Daily preparation against controlled read-only broker responses."""

import asyncio
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest

from app.domain.live.option_strategy import OptionIndex
from app.domain.model2.market import EXCHANGE_ZONE
from app.infrastructure.live.option_preparation import (
    OptionMarketProfile,
    calendar_body,
    collect_option_preparation,
    restore_calendar,
)
from app.infrastructure.live.upstox.rest import UpstoxMarketDataError

DAY = date(2026, 11, 30)
NOW = datetime(2026, 11, 30, 8, tzinfo=EXCHANGE_ZONE)


class Broker:
    def __init__(self, index=OptionIndex.NIFTY):
        self.index = index
        self.exchange = "BSE" if index == OptionIndex.SENSEX else "NSE"
        self.segment = "BFO" if index == OptionIndex.SENSEX else "NFO"
        self.spot = f"{self.exchange}_INDEX|PINNED"
        self.vix = "NSE_INDEX|VIX"
        self.calls = []
        self.rows = []
        dates = (
            [(date(2026, 12, 29), False)]
            if index == OptionIndex.BANKNIFTY
            else [(date(2026, 12, 1), True), (date(2026, 12, 29), False)]
        )
        for expiry, weekly in dates:
            for kind, strike in (("CE", 25400), ("PE", 23000)):
                self.rows.append(
                    {
                        "instrument_key": f"{self.exchange}_FO|{len(self.rows) + 1}",
                        "exchange": self.exchange,
                        "segment": f"{self.exchange}_FO",
                        "instrument_type": kind,
                        "expiry": expiry.isoformat(),
                        "weekly": weekly,
                        "underlying_key": self.spot,
                        "lot_size": 65 if weekly else 25,
                        "tick_size": 5,
                        "strike_price": strike,
                    }
                )

    async def option_contracts(self, key):
        self.calls.append(("contracts", key))
        return self.rows

    async def market_timings(self, day):
        self.calls.append(("timings", day))
        if day.weekday() >= 5:  # This controlled provider's session calendar.
            return []
        opened = datetime.combine(day, time(9, 15), EXCHANGE_ZONE)
        closed = datetime.combine(day, time(15, 30), EXCHANGE_ZONE)
        return [
            {
                "exchange": self.segment,
                "start_time": int(opened.timestamp() * 1000),
                "end_time": int(closed.timestamp() * 1000),
            }
        ]

    async def market_holidays(self, day):
        return []

    async def search_instruments(self, *, query, exchange, instrument_type):
        key = self.vix if query == "VIX" else self.spot
        return [
            {
                "instrument_key": key,
                "instrument_type": "INDEX",
                "exchange": exchange,
                "segment": key.partition("|")[0],
            }
        ]

    async def full_quotes(self, keys):
        return {
            key: {
                "instrument_token": key,
                "last_price": 14 if key == self.vix else 25000,
                "ohlc": {"close": 14 if key == self.vix else 24900},
            }
            for key in keys
        }

    def profile(self):
        return OptionMarketProfile(
            index=self.index,
            spot_key=self.spot,
            vix_key=self.vix,
            tick_factor=Decimal("0.01"),
            tick_reference="controlled tick units",
        )


@pytest.fixture
def fast_preparation(monkeypatch):
    sleep = asyncio.sleep

    async def no_delay(delay):
        await sleep(0)

    monkeypatch.setattr("app.infrastructure.live.option_preparation.asyncio.sleep", no_delay)


@pytest.mark.parametrize("index", list(OptionIndex))
def test_collects_each_exchange_with_explicit_monthly_classification(index, fast_preparation):
    market = Broker(index)
    result = asyncio.run(
        collect_option_preparation(market, market.profile(), session_date=DAY, clock=lambda: NOW)
    )
    assert result.profile.index == index
    assert result.calendar.monthly_expiries == (date(2026, 12, 29),)
    assert result.calendar.hedge_entry_day(date(2026, 12, 29)) == DAY
    assert len(result.instruments) == len(market.rows) + 2
    assert result.spot == Decimal(25000)
    assert result.previous_close == Decimal(24900)
    assert all(
        row.tick_size == Decimal("0.05") for row in result.instruments if row.requirement.expiry
    )
    assert len(result.timing_evidence) >= 45
    assert restore_calendar(calendar_body(result.calendar)) == result.calendar
    assert not any(call[0] == "orders" for call in market.calls)


@pytest.mark.parametrize("problem", ["missing_flag", "conflicting_flag", "weekly_bank", "empty"])
def test_bad_contract_classification_blocks_before_calendar_queries(problem, fast_preparation):
    market = Broker(OptionIndex.BANKNIFTY if problem == "weekly_bank" else OptionIndex.NIFTY)
    if problem == "missing_flag":
        market.rows[0].pop("weekly")
    elif problem == "conflicting_flag":
        market.rows[1]["weekly"] = not market.rows[0]["weekly"]
    elif problem == "weekly_bank":
        market.rows[0]["weekly"] = True
    else:
        market.rows = []
    with pytest.raises(ValueError):
        asyncio.run(
            collect_option_preparation(
                market, market.profile(), session_date=DAY, clock=lambda: NOW
            )
        )
    assert not any(call[0] == "timings" for call in market.calls)


def test_provider_denial_does_not_manufacture_a_preparation(fast_preparation):
    market = Broker(OptionIndex.SENSEX)

    async def denied(key):
        raise UpstoxMarketDataError("Upstox denied market-data access")

    market.option_contracts = denied
    with pytest.raises(UpstoxMarketDataError):
        asyncio.run(
            collect_option_preparation(
                market, market.profile(), session_date=DAY, clock=lambda: NOW
            )
        )


def test_daily_preparation_rejects_another_ist_date():
    market = Broker()
    with pytest.raises(ValueError, match="IST date"):
        asyncio.run(
            collect_option_preparation(
                market, market.profile(), session_date=DAY - timedelta(days=1), clock=lambda: NOW
            )
        )


@pytest.mark.parametrize(
    ("close", "kind"),
    [
        (time(15, 30), "NORMAL"),
        (time(15, 40), "NORMAL"),  # NSE regular F&O close from 3 Aug 2026
        (time(15, 45), "NORMAL"),  # NSE regular F&O close from 7 Dec 2026
        (time(15, 0), "SPECIAL"),
        (time(13, 0), "SPECIAL"),
    ],
)
def test_regular_derivative_closes_are_normal_sessions(close, kind, fast_preparation):
    class ExtendedHours(Broker):
        async def market_timings(self, day):
            if day.weekday() >= 5:
                return []
            opened = datetime.combine(day, time(9, 15), EXCHANGE_ZONE)
            closed = datetime.combine(day, close, EXCHANGE_ZONE)
            return [
                {
                    "exchange": self.segment,
                    "start_time": int(opened.timestamp() * 1000),
                    "end_time": int(closed.timestamp() * 1000),
                }
            ]

    market = ExtendedHours(OptionIndex.NIFTY)
    result = asyncio.run(
        collect_option_preparation(market, market.profile(), session_date=DAY, clock=lambda: NOW)
    )
    session = result.calendar.calendar.session(DAY)
    assert session is not None and session.kind == kind
    if kind == "NORMAL":
        assert (session.opens_at, session.closes_at) == (time(9, 15), time(15, 30))
    else:
        assert session.closes_at == close
