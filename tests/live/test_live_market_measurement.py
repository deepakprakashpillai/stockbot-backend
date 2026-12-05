from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from app.application.live import feed_measurement
from app.application.live.feed_measurement import (
    BasketObservationMarker,
    BasketReadinessMeasurement,
    LegBookMeasurement,
    require_marker_coverage,
)
from app.cli import probe_live_market
from app.domain.live.events import InputOrigin
from app.domain.live.quotes import QuoteField, QuotePatch
from app.domain.model2.models import Side
from app.infrastructure.live.upstox.proto import MarketDataFeed_pb2 as proto
from app.infrastructure.live.upstox.rest import UpstoxMarketDataError
from app.infrastructure.live.upstox.stream import FeedPacket
from scripts.measure_model2_books import SPOT, observation_legs, observation_manifest, pinned_legs


def test_capture_preflight_rejects_markers_before_the_start_or_at_the_end():
    start = datetime(2026, 11, 23, 8, 58, 58, tzinfo=UTC)
    in_window = BasketObservationMarker(start + timedelta(minutes=1), closing=False)
    at_end = BasketObservationMarker(start + timedelta(minutes=19), closing=False)
    missed = BasketObservationMarker(start - timedelta(seconds=1), closing=False)
    require_marker_coverage((in_window,), start, 1140)
    with pytest.raises(ValueError, match="Requested markers outside the capture window") as error:
        require_marker_coverage((in_window, at_end, missed), start, 1140)
    assert at_end.at.isoformat() in str(error.value)
    assert missed.at.isoformat() in str(error.value)
    assert in_window.at.isoformat() not in str(error.value)


def test_clock_marker_readiness_uses_current_depth_on_the_correct_side():
    now = datetime(2026, 11, 23, 9, 49, 30, tzinfo=UTC)
    marker = BasketObservationMarker(now + timedelta(seconds=30), closing=False)
    close_marker = BasketObservationMarker(marker.at, closing=True)
    missed = BasketObservationMarker(now - timedelta(seconds=1), closing=False)
    legs = {"A": (Side.SELL, 65), "B": (Side.BUY, 65), "C": (Side.SELL, 65), "D": (Side.BUY, 65)}
    sample = BasketReadinessMeasurement(legs, (marker, close_marker, missed), now, 0)

    def book(key: str, bid_units: int = 65) -> QuotePatch:
        return QuotePatch(
            key,
            now,
            InputOrigin.WS_UPDATE,
            {
                QuoteField.BID_PRICE: Decimal(99),
                QuoteField.ASK_PRICE: Decimal(100),
                QuoteField.BID_UNITS: bid_units,
                QuoteField.ASK_UNITS: 65,
            },
        )

    sample.observe(tuple(book(key) for key in legs), 0, None)
    # At this cut the cached B/C/D books are stale. Refreshing them only qualifies exits.
    sample.observe((book("A", 1),), 31_000_000_000, None)
    sample.observe(tuple(book(key) for key in ("B", "C", "D")), 32_000_000_000, None)
    assert marker not in sample.results
    sample.observe((), 33_000_000_000, "CLOSING_END")
    sample.observe((book("A"),), 34_000_000_000, "NORMAL_OPEN")
    assert marker not in sample.results
    sample.observe(tuple(book(key) for key in ("B", "C", "D")), 35_000_000_000, None)
    assert [row["marker_to_basket_seconds"] for row in sample.report(40_000_000_000)] == [
        5,
        2,
        None,
    ]
    assert sample.report(40_000_000_000)[2]["status"] == "OUTSIDE_CAPTURE"


def test_book_measurement_preserves_empty_minutes_and_distinguishes_missing_depth():
    received_at = datetime(2026, 11, 22, tzinfo=UTC)
    leg = LegBookMeasurement(0)
    book = {
        QuoteField.BID_PRICE: Decimal("99"),
        QuoteField.ASK_PRICE: Decimal("101"),
        QuoteField.BID_UNITS: 0,
        QuoteField.ASK_UNITS: 130,
    }
    leg.observe(QuotePatch("FIXTURE|LEG", received_at, InputOrigin.WS_INITIAL_SNAPSHOT, book), 0)
    leg.observe(
        QuotePatch(
            "FIXTURE|LEG",
            received_at,
            InputOrigin.WS_UPDATE,
            {QuoteField.LAST_PRICE: Decimal("100")},
        ),
        2_000_000_000,
    )
    leg.observe(QuotePatch("FIXTURE|LEG", received_at, InputOrigin.WS_UPDATE, book), 5_000_000_000)
    leg.observe(
        QuotePatch(
            "FIXTURE|LEG",
            received_at,
            InputOrigin.WS_UPDATE,
            {QuoteField.BID_PRICE: Decimal("102"), QuoteField.ASK_PRICE: Decimal("101")},
        ),
        125_000_000_000,
    )
    report = leg.report(131)
    assert report == {
        "book_updates": 2,
        "updates_per_minute": [1, 0, 1],
        "gap_seconds": {"median": 120.0, "longest": 120.0},
        "valid_two_sided_prices": 1,
        "spread_points": {"min": "2", "median": "2", "max": "2"},
        "spread_percent_of_mid": {"min": "2", "median": "2", "max": "2"},
        "bid_quantity": {"min": "0", "median": "0", "max": "0"},
        "ask_quantity": {"min": "130", "median": "130", "max": "130"},
    }


def test_measurement_rejects_reordered_receipts_and_bounds_memory(monkeypatch):
    monkeypatch.setattr(feed_measurement, "MAX_BOOK_OBSERVATIONS", 2)
    leg = LegBookMeasurement(0)
    patch = QuotePatch(
        "FIXTURE|LEG", datetime.now(UTC), InputOrigin.WS_UPDATE, {QuoteField.BID_PRICE: Decimal(1)}
    )
    leg.observe(patch, 2)
    with pytest.raises(ValueError, match="out of order"):
        leg.observe(patch, 1)
    leg.observe(patch, 3)
    with pytest.raises(ValueError, match="budget"):
        leg.observe(patch, 4)
    assert leg.report(5)["book_updates"] == 2


def test_observation_manifest_pins_listed_expiry_and_rejects_duplicate_strikes():
    session = date(2026, 11, 22)
    expiry = date(2026, 11, 23)
    rows = [
        {
            "underlying_key": SPOT,
            "expiry": expiry.isoformat(),
            "segment": "NSE_FO",
            "instrument_type": kind,
            "strike_price": strike,
            "instrument_key": f"NSE_FO|{index}",
            "lot_size": 65,
        }
        for index, (kind, strike) in enumerate(
            (("CE", 25250), ("CE", 25450), ("PE", 24750), ("PE", 24550))
        )
    ]
    future = [row | {"expiry": "2026-12-01"} for row in rows]
    actual_expiry, legs = observation_legs(
        future + rows, session, Decimal(25000), Decimal(16), requested_expiry=None
    )
    assert actual_expiry == expiry
    keys = tuple(row["instrument_key"] for row in rows)
    pinned = pinned_legs(future + rows, expiry, keys)
    assert pinned == legs
    identity = observation_manifest(session, expiry, legs)
    assert observation_manifest(session, expiry, pinned) == identity
    assert observation_manifest(expiry, expiry, pinned) != identity
    changed_lot = [legs[0] | {"lot_size": 75}, *legs[1:]]
    assert observation_manifest(session, expiry, changed_lot)["sha256"] != identity["sha256"]
    with pytest.raises(ValueError, match="exact expiry"):
        pinned_legs(future, expiry, keys)
    with pytest.raises(ValueError, match="distinct"):
        pinned_legs(rows, expiry, (keys[0],) * 4)
    assert [(item["key"], item["lot_size"]) for item in legs] == [
        (f"NSE_FO|{i}", 65) for i in range(4)
    ]
    with pytest.raises(ValueError, match="ambiguous"):
        observation_legs(
            rows + rows[:1], session, Decimal(25000), Decimal(16), requested_expiry=expiry
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("interrupted", "pre_open"), [(False, False), (True, False), (False, True)]
)
async def test_probe_reports_four_decoded_books_and_marks_interruption(
    monkeypatch, interrupted, pre_open
):
    keys = tuple(f"FIXTURE|LEG{number}" for number in range(4))
    now = datetime(2026, 11, 22, tzinfo=UTC)
    frame = proto.FeedResponse(type=proto.live_feed, currentTs=int(now.timestamp() * 1000))
    for key in keys:
        quote = frame.feeds[key].fullFeed.marketFF.marketLevel.bidAskQuote.add()
        quote.bidP, quote.askP, quote.bidQ, quote.askQ = 99, 101, 65, 130

    async def packets(_market, subscribed, **_kwargs):
        assert subscribed == keys
        if pre_open:
            yield FeedPacket(frame.SerializeToString(), now, 500_000_000)
            status = proto.FeedResponse(type=proto.market_info, currentTs=frame.currentTs)
            status.marketInfo.segmentStatus["NSE_FO"] = proto.NORMAL_OPEN
            yield FeedPacket(status.SerializeToString(), now + timedelta(seconds=1), 1_000_000_000)
        yield FeedPacket(frame.SerializeToString(), now, 2_000_000_000)
        if interrupted:
            raise UpstoxMarketDataError("Fixture connection ended")

    settings = SimpleNamespace(
        live_data_enabled=True,
        live_max_instruments=4,
        upstox_token_file=None,
        live_provider_read_timeout_seconds=5,
        live_provider_open_timeout_seconds=5,
        live_provider_max_packet_bytes=4096,
    )

    class FixtureClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    ticks = iter((0, 3_000_000_000 if interrupted else 1_500_000_000_000))
    monkeypatch.setattr(probe_live_market, "get_settings", lambda: settings)
    monkeypatch.setattr(probe_live_market, "datetime", FixtureClock)
    monkeypatch.setattr(probe_live_market, "monotonic_ns", lambda: next(ticks))
    monkeypatch.setattr(probe_live_market, "read_bearer", lambda _: SecretStr("fixture"))
    monkeypatch.setattr(probe_live_market, "packets", packets)
    result = await probe_live_market._probe(
        keys,
        25 * 60,
        measure_books=True,
        basket_legs={key: (Side.SELL if i % 2 else Side.BUY, 65) for i, key in enumerate(keys)},
        markers=(BasketObservationMarker(now + timedelta(seconds=1), closing=False),),
        require_open_status=pre_open,
    )
    assert result["status"] == ("MEASUREMENT_INTERRUPTED" if interrupted else "MEASURED")
    assert result["packets"] == (3 if pre_open else 1) and result["requested_seconds"] == 1500
    assert set(result["legs"]) == set(keys)
    expected = [1] if interrupted else [1] + [0] * 24
    assert all(book["updates_per_minute"] == expected for book in result["legs"].values())
    assert result["basket_readiness"]["markers"][0]["marker_to_basket_seconds"] == 1
    if pre_open:
        assert result["first_normal_open_received_at"] == (now + timedelta(seconds=1)).isoformat()
