"""Controlled-calendar, candle and contract cases for expanded paper preparation."""

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.db.models.live import LiveInstrumentSnapshot
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.option_calendar import OptionCalendar, ScheduledKind
from app.domain.live.option_contracts import (
    DailyOptionMaster,
    SubscriptionCapacityError,
    subscription_union,
)
from app.domain.live.option_inputs import normalized_opening_gap, select_option_entry_inputs
from app.domain.live.option_strategy import OptionIndex, OptionModel
from app.domain.live.option_volatility import relative_volatility
from app.domain.live.values import canonical_hash
from app.domain.model2.calendar import Model2Calendar, Model2Session
from app.domain.model2.market import EXCHANGE_ZONE, Provenance
from app.infrastructure.live.option_metadata import daily_master_from_snapshots


def calendar_for(index=OptionIndex.NIFTY, *, holiday=None, special=None):
    first, last = date(2026, 10, 30), date(2026, 12, 31)
    # Weekdays describe this test fixture only; the implementation reads sessions.
    days = tuple(first + timedelta(days=n) for n in range((last - first).days + 1))
    sessions = tuple(
        Model2Session(
            day,
            "SPECIAL" if day == special else "NORMAL",
            time(9, 15),
            time(13) if day == special else time(15, 30),
        )
        for day in days
        if day.weekday() < 5 and day != holiday
    )
    expiries = (
        (date(2026, 12, 29),)
        if index == OptionIndex.BANKNIFTY
        else (date(2026, 11, 23), date(2026, 12, 1), date(2026, 12, 29))
    )
    calendar = Model2Calendar(
        "controlled-v1",
        first,
        last,
        sessions,
        expiries,
        Provenance("controlled exchange calendar", "a" * 64),
        "fixture expiry list",
    )
    return OptionCalendar(index, calendar, (date(2026, 12, 29),))


def entries(calendar, day, model):
    return tuple(
        row
        for row in calendar.events_on(day)
        if row.model == model and row.kind == ScheduledKind.ENTRY
    )


def test_actual_holiday_shifted_expiry_and_calendar_days_do_not_use_weekday_rules():
    calendar = calendar_for()
    event = entries(calendar, date(2026, 11, 20), OptionModel.MODEL6)[0]
    assert event.expiry == date(2026, 11, 23)  # A sourced Monday expiry.
    shifted = calendar_for(holiday=date(2026, 11, 30))
    event = entries(shifted, date(2026, 11, 27), OptionModel.MODEL6)[0]
    assert event.expiry == date(2026, 12, 1)
    assert (event.expiry - event.at.date()).days == 4


def test_monthly_hedge_entry_and_per_index_identity():
    calendar = calendar_for()
    assert calendar.hedge_entry_day(date(2026, 12, 29)) == date(2026, 11, 30)
    hedge = entries(calendar, date(2026, 11, 30), OptionModel.MONTHLY_HEDGE)
    assert [row.at.time() for row in hedge] == [time(15, 20), time(15, 25)]
    bank = entries(
        calendar_for(OptionIndex.BANKNIFTY), date(2026, 11, 30), OptionModel.MONTHLY_HEDGE
    )
    assert hedge[0].key != bank[0].key
    assert (
        entries(calendar_for(OptionIndex.BANKNIFTY), date(2026, 11, 30), OptionModel.MODEL6) == ()
    )


def test_expiry_day_entries_and_exits_are_distinct_and_stable():
    calendar = calendar_for()
    rows = calendar.events_on(date(2026, 12, 1))
    assert [row.at.time() for row in entries(calendar, date(2026, 12, 1), OptionModel.MODEL4)] == [
        time(9, 20),
        time(9, 25),
    ]
    assert any(
        row.kind == ScheduledKind.OPENING_STOP and row.at.time() == time(9, 15) for row in rows
    )
    assert any(
        row.kind == ScheduledKind.TIME_EXIT and row.at.time() == time(14, 30) for row in rows
    )
    assert len({row.key for row in rows}) == len(rows)
    assert rows == calendar.events_on(date(2026, 12, 1))
    assert calendar.events_on(date(2026, 11, 29)) == ()


def test_special_entry_skips_without_makeup_retry():
    calendar = calendar_for(special=date(2026, 11, 30))
    for model in (OptionModel.MODEL2, OptionModel.MODEL6, OptionModel.MONTHLY_HEDGE):
        rows = entries(calendar, date(2026, 11, 30), model)
        assert len(rows) == 1 and rows[0].skip_reason == "SKIP_SESSION"


def test_model2_special_expiry_rule_is_not_silently_added_to_model6():
    calendar = calendar_for(special=date(2026, 12, 1))
    assert (
        entries(calendar, date(2026, 11, 30), OptionModel.MODEL2)[0].skip_reason == "SKIP_SESSION"
    )
    assert entries(calendar, date(2026, 11, 30), OptionModel.MODEL6)[0].skip_reason is None


def test_incomplete_monthly_entry_coverage_and_unclassified_bank_expiries_reject():
    calendar = calendar_for()
    short = replace(
        calendar.calendar,
        coverage_start=date(2026, 11, 30),
        sessions=tuple(
            row for row in calendar.calendar.sessions if row.session_date >= date(2026, 11, 30)
        ),
        weekly_expiries=(date(2026, 12, 29),),
    )
    with pytest.raises(ValueError, match="cover"):
        OptionCalendar(OptionIndex.NIFTY, short, (date(2026, 12, 29),)).hedge_entry_day(
            date(2026, 12, 29)
        )
    with pytest.raises(ValueError, match="monthly only"):
        OptionCalendar(OptionIndex.BANKNIFTY, calendar.calendar, calendar.monthly_expiries)


def event_base():
    end = datetime(2026, 11, 30, 15, 20, tzinfo=EXCHANGE_ZONE)
    cut = InputEnvelope(
        uuid4(),
        uuid4(),
        20,
        InputKind.TIMER,
        None,
        None,
        end + timedelta(seconds=1),
        end + timedelta(seconds=1),
        1,
        1,
        InputOrigin.SYSTEM,
        "c" * 64,
        {},
        (),
    )
    return end, cut


def candle(cut, key, value, end, sequence):
    return replace(
        cut,
        kind=InputKind.BAR_FINAL,
        origin=InputOrigin.REST_HISTORY,
        instrument_key=key,
        sequence=sequence,
        source_at=end,
        received_at=end,
        available_at=end,
        payload={
            "start": (end - timedelta(minutes=5)).isoformat(),
            "end": end.isoformat(),
            "close": str(value),
            "fidelity": "PROVIDER_COMPLETE",
        },
    )


def quote(cut, key, age):
    return replace(
        cut,
        kind=InputKind.QUOTE_PATCH,
        origin=InputOrigin.WS_UPDATE,
        instrument_key=key,
        sequence=10,
        received_at=cut.available_at - timedelta(seconds=age),
        available_at=cut.available_at - timedelta(seconds=age),
        payload={"fields": {"last_price": "100"}},
    )


def select(cut, end, bars=(), live=None):
    return select_option_entry_inputs(
        cut=cut,
        decision_at=end,
        spot_key="SPOT|INDEX",
        vix_key="VIX|INDEX",
        bars=bars,
        live=live or {},
    )


def test_retry_uses_next_completed_candle_without_changing_legacy_model2():
    end, cut = event_base()
    first = (candle(cut, "SPOT|INDEX", 25000, end, 2), candle(cut, "VIX|INDEX", 14, end, 3))
    retry = end + timedelta(minutes=5)
    retry_cut = replace(
        cut, received_at=retry + timedelta(seconds=1), available_at=retry + timedelta(seconds=1)
    )
    second = (candle(cut, "SPOT|INDEX", 25100, retry, 5), candle(cut, "VIX|INDEX", 15, retry, 6))
    assert select(cut, end, first).spot.value == 25000
    assert select(retry_cut, retry, first + second).spot.value == 25100
    assert select(retry_cut, retry, first) is None


@pytest.mark.parametrize(
    "kind,age,valid",
    [("spot", 9, True), ("spot", 10, False), ("vix", 299, True), ("vix", 300, False)],
)
def test_fallback_ages_are_strict_boundaries(kind, age, valid):
    end, cut = event_base()
    live = {
        "SPOT|INDEX": quote(cut, "SPOT|INDEX", age if kind == "spot" else 1),
        "VIX|INDEX": quote(cut, "VIX|INDEX", age if kind == "vix" else 1),
    }
    result = select(cut, end, live=live)
    assert (result is not None) is valid
    if result:
        assert result.spot.source == "LIVE_FALLBACK"


def test_future_candle_and_previous_connection_fallback_are_not_visible():
    end, cut = event_base()
    spot = candle(cut, "SPOT|INDEX", 25000, end, 2)
    vix = candle(cut, "VIX|INDEX", 14, end, 3)
    assert (
        select(cut, end, (spot, replace(vix, available_at=cut.available_at + timedelta(seconds=1))))
        is None
    )
    assert (
        select(
            cut,
            end,
            (spot,),
            {"VIX|INDEX": replace(quote(cut, "VIX|INDEX", 1), connection_generation=0)},
        )
        is None
    )


def test_conflicting_completed_candles_are_not_arbitrarily_chosen():
    end, cut = event_base()
    bars = (candle(cut, "SPOT|INDEX", 25000, end, 2), candle(cut, "SPOT|INDEX", 25100, end, 3))
    with pytest.raises(ValueError, match="Conflicting"):
        select(cut, end, bars)


def test_gap_boundary_and_missing_close_are_explicit_inputs():
    value = normalized_opening_gap(
        Decimal(25400), Decimal(25300), Decimal(14), volatility_ratio=Decimal(1)
    )
    assert Decimal("0.44") < value < Decimal("0.46")
    with pytest.raises(ValueError):
        normalized_opening_gap(Decimal(25400), Decimal(0), Decimal(14), volatility_ratio=Decimal(1))


def snapshot(expiry, lot, strike=25000):
    key = f"NSE_FO|{expiry}-{strike}"
    record = {
        "instrument_key": key,
        "underlying_key": "NSE_INDEX|PINNED",
        "exchange": "NSE",
        "expiry": expiry.isoformat(),
        "instrument_type": "PE",
        "lot_size": lot,
        "strike_price": str(strike),
        "tick_size": "5",
    }
    raw = {"record": record, "tick_conversion": "0.01"}
    return LiveInstrumentSnapshot(
        id=uuid4(),
        provider_key=key,
        snapshot_date=date(2026, 11, 24),
        expiry=expiry,
        instrument_type="PE",
        segment="NSE_FO",
        lot_size=lot,
        tick_size=Decimal("0.05"),
        raw_metadata=raw,
        content_hash=canonical_hash(raw),
    )


def master(rows):
    return daily_master_from_snapshots(
        rows,
        index=OptionIndex.NIFTY,
        session_date=date(2026, 11, 24),
        underlying_key="NSE_INDEX|PINNED",
    )


def test_contract_lot_sizes_follow_each_pinned_expiry_and_snapshot_hash():
    rows = [snapshot(date(2026, 12, 29), 20), snapshot(date(2027, 1, 26), 25)]
    result = master(rows)
    assert [row.leg("BUY").lot_size for row in result.contracts] == [20, 25]
    rows[0].lot_size = 65
    with pytest.raises(ValueError, match="identity"):
        master(rows)


def test_stale_ambiguous_or_inconsistent_contract_master_rejects():
    row = snapshot(date(2026, 12, 29), 65)
    row.snapshot_date = date(2026, 11, 23)
    with pytest.raises(ValueError):
        master([row])
    row.snapshot_date = date(2026, 11, 24)
    with pytest.raises(ValueError, match="ambiguous"):
        master([row, row])
    result = master([row])
    other = result.contracts[0].model_copy(
        update={
            "snapshot_id": uuid4(),
            "key": "NSE_FO|OTHER",
            "strike": Decimal(24500),
            "lot_size": 20,
        }
    )
    with pytest.raises(ValueError, match="inconsistent"):
        DailyOptionMaster(OptionIndex.NIFTY, result.session_date, (*result.contracts, other))


def test_subscription_union_never_drops_open_or_distant_hedge_legs():
    row = snapshot(date(2026, 12, 29), 65, strike=23000)
    result = master([row])
    assert result.candidates(Decimal(25000), (row.expiry,)) == ()
    args = dict(
        candidates=(),
        open_legs=("NSE_FO|OPEN",),
        hedge_legs=(row.provider_key,),
        index_keys=("NSE_INDEX|PINNED",),
    )
    assert row.provider_key in subscription_union(**args, cap=3)
    with pytest.raises(SubscriptionCapacityError) as caught:
        subscription_union(**args, cap=2)
    assert caught.value.requested == 3


@pytest.mark.parametrize("power,expected", [(3, Decimal("1.6")), (Decimal("0.2"), Decimal("0.8"))])
def test_ratio_requires_explicit_window_and_caps_without_future_closes(power, expected):
    days = tuple(date(2026, 11, 1) + timedelta(days=n) for n in range(5))
    nifty = dict(zip(days, map(Decimal, (100, 103, 101, 106, 102)), strict=True))
    own = {day: (value / 100) ** power * 100 for day, value in nifty.items()}
    result = relative_volatility(
        own, nifty, as_of=date(2026, 11, 6), past_sessions=days, return_count=4
    )
    assert result.value == expected
    assert result.flags == ()
    with pytest.raises(ValueError, match="before today"):
        relative_volatility(own, nifty, as_of=days[-1], past_sessions=days, return_count=4)


def test_ratio_missing_data_uses_flagged_default_but_zero_denominator_stays_unresolved():
    days = tuple(date(2026, 11, 1) + timedelta(days=n) for n in range(3))
    result = relative_volatility(
        {}, {}, as_of=date(2026, 11, 6), past_sessions=days, return_count=2
    )
    assert result.value == Decimal("1.2") and result.flags == ("R_DEFAULT",)
    closes = dict.fromkeys(days, Decimal(100))
    with pytest.raises(ValueError, match="D02_UNRESOLVED"):
        relative_volatility(
            closes, closes, as_of=date(2026, 11, 6), past_sessions=days, return_count=2
        )
