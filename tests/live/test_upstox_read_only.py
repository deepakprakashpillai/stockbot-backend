import json
from contextlib import aclosing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from pydantic import SecretStr

from app.domain.live.events import InputOrigin
from app.domain.live.quality import BookQuality, book_quality, session_is_open
from app.domain.live.quotes import QuoteField, QuotePatch, QuoteView
from app.infrastructure.live.upstox import stream
from app.infrastructure.live.upstox.auth import UpstoxAuthenticationError, read_bearer
from app.infrastructure.live.upstox.metadata import option_snapshot, utc_from_milliseconds
from app.infrastructure.live.upstox.rest import UpstoxMarketData, UpstoxMarketDataError


def test_token_loader_does_not_expose_file_or_bearer(tmp_path):
    path = tmp_path / "private-token-location.json"
    path.write_text('{"access_token":"fixture-bearer"}')
    assert read_bearer(path).get_secret_value() == "fixture-bearer"
    assert "fixture-bearer" not in repr(read_bearer(path))
    path.write_text('{"access_token":"unsafe\\nvalue"}')
    with pytest.raises(UpstoxAuthenticationError) as caught:
        read_bearer(path)
    assert path.name not in str(caught.value)
    assert "unsafe" not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("statuses", "expected", "count"),
    [
        ([401], UpstoxAuthenticationError, 1),
        ([403], UpstoxMarketDataError, 1),
        ([302], UpstoxMarketDataError, 1),
        ([429, 200], None, 2),
        ([503, 503, 503], UpstoxMarketDataError, 3),
    ],
)
async def test_quote_path_has_fixed_host_bounded_retries_and_safe_failures(
    statuses, expected, count
):
    calls = []

    def serve(request):
        calls.append(request)
        assert request.method == "GET"
        assert request.url.host == "api.upstox.com"
        assert request.url.path == "/v2/market-quote/quotes"
        assert request.url.params["instrument_key"] == "NSE_INDEX|Nifty 50"
        assert request.headers["authorization"] == "Bearer fixture-bearer"
        status = statuses[len(calls) - 1]
        return httpx.Response(
            status,
            headers={"Retry-After": "0", "Location": "https://unexpected.invalid/path"},
            content=b'{"status":"success","data":{"price":1.25,"fixture":"private-body"}}',
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        reader = UpstoxMarketData(client, SecretStr("fixture-bearer"), timeout=1)
        if expected is None:
            assert (await reader.full_quotes(("NSE_INDEX|Nifty 50",)))["price"] == Decimal("1.25")
        else:
            with pytest.raises(expected) as caught:
                await reader.full_quotes(("NSE_INDEX|Nifty 50",))
            assert "fixture-bearer" not in str(caught.value)
            assert "private-body" not in str(caught.value)
    assert len(calls) == count


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host", "allowed"),
    [("feed.upstox.com", True), ("feed.upstox.com.example.org", False), ("evil.net", False)],
)
async def test_feed_address_checks_host_and_masks_signature(host, allowed):
    uri = f"wss://{host}/market-data-feeder/v3/upstox-developer-api/feeds?code=fixture-code"

    def serve(request):
        assert request.url.path == "/v3/feed/market-data-feed/authorize"
        return httpx.Response(
            200, json={"status": "success", "data": {"authorized_redirect_uri": uri}}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        reader = UpstoxMarketData(client, SecretStr("fixture-bearer"), timeout=1)
        if allowed:
            address = await reader.authorize_feed()
            assert address.get_secret_value() == uri
            assert "fixture-code" not in repr(address)
        else:
            with pytest.raises(UpstoxMarketDataError) as caught:
                await reader.authorize_feed()
            assert "fixture-code" not in str(caught.value)


def test_ltp_update_does_not_refresh_old_book_and_zero_is_distinct():
    instrument = "FIXTURE|A"
    first = datetime(2026, 1, 1, tzinfo=UTC)
    source = first - timedelta(milliseconds=30)
    origin = InputOrigin.WS_UPDATE
    initial = QuotePatch(
        instrument,
        first,
        InputOrigin.WS_INITIAL_SNAPSHOT,
        {QuoteField.BID_PRICE: Decimal("10"), QuoteField.BID_UNITS: 20},
        {QuoteField.BID_PRICE: source},
    )
    view = QuoteView(instrument).apply(initial, 1)
    later = first + timedelta(seconds=1)
    view = view.apply(
        QuotePatch(instrument, later, origin, {QuoteField.LAST_PRICE: Decimal("11")}), 2
    )
    bid = view.fields[QuoteField.BID_PRICE]
    assert (bid.received_at, bid.source_at, bid.sequence, bid.origin) == (
        first,
        source,
        1,
        InputOrigin.WS_INITIAL_SNAPSHOT,
    )
    assert view.fields[QuoteField.BID_UNITS].sequence == 1
    assert QuoteField.ASK_PRICE not in view.fields
    view = view.apply(
        QuotePatch(
            instrument, later, origin, {QuoteField.ASK_PRICE: None, QuoteField.BID_UNITS: 0}
        ),
        3,
    )
    assert view.fields[QuoteField.ASK_PRICE].value is None
    assert view.fields[QuoteField.BID_UNITS].value == 0
    assert book_quality(view.fields) == BookQuality.UNAVAILABLE


@pytest.mark.parametrize(
    ("ask", "units", "quality"),
    [
        (Decimal("9"), 10, BookQuality.CROSSED),
        (Decimal("11"), 0, BookQuality.UNQUOTABLE),
        (Decimal("11"), 10, BookQuality.READY),
    ],
)
def test_book_price_and_depth_quality(ask, units, quality):
    patch = QuotePatch(
        "FIXTURE|A",
        datetime(2026, 1, 1, tzinfo=UTC),
        InputOrigin.WS_UPDATE,
        {
            QuoteField.BID_PRICE: Decimal("10"),
            QuoteField.ASK_PRICE: ask,
            QuoteField.BID_UNITS: 10,
            QuoteField.ASK_UNITS: units,
        },
    )
    assert book_quality(QuoteView(patch.instrument_key).apply(patch, 1).fields) == quality


def test_provider_timestamp_conversion_and_calendar_gate():
    opens = utc_from_milliseconds(1_704_080_700_000)
    assert opens == datetime(2024, 1, 1, 3, 45, tzinfo=UTC)
    with pytest.raises(UpstoxMarketDataError, match="epoch-millisecond"):
        utc_from_milliseconds(1_704_080_700)
    closes = opens + timedelta(hours=6, minutes=15)
    assert session_is_open(opens, exchange_open=True, qualified_window=(opens, closes))
    assert not session_is_open(closes, exchange_open=True, qualified_window=(opens, closes))
    assert not session_is_open(opens, exchange_open=None, qualified_window=(opens, closes))
    assert not session_is_open(opens, exchange_open=True, qualified_window=None)


def test_selected_option_checks_actual_lot_expiry_and_applicable_date():
    observed = datetime(2026, 1, 1, 4, tzinfo=UTC)
    expiry = date(2026, 1, 8)
    row = {
        "instrument_key": "NSE_FO|fixture",
        "underlying_key": "NSE_INDEX|fixture",
        "segment": "NSE_FO",
        "expiry": expiry.isoformat(),
        "instrument_type": "CE",
        "lot_size": 10,
        "tick_size": 5,
    }
    expected = dict(
        instrument_key=row["instrument_key"],
        underlying_key=row["underlying_key"],
        session_date=observed.date(),
        expiry=expiry,
        observed_at=observed,
        fetched_at=observed - timedelta(minutes=10),
        max_age=timedelta(days=1),
    )
    original = option_snapshot(row, **expected)
    assert original.lot_size == 10 and original.raw_tick_size == Decimal("5")
    corrected = option_snapshot(row | {"lot_size": 20}, **expected)
    assert corrected.raw_hash != original.raw_hash
    with pytest.raises(UpstoxMarketDataError, match="lot size"):
        option_snapshot(row | {"lot_size": 0}, **expected)
    with pytest.raises(UpstoxMarketDataError, match="selected contract"):
        option_snapshot(row | {"expiry": "2026-01-15"}, **expected)
    with pytest.raises(UpstoxMarketDataError, match="stale"):
        option_snapshot(row, **(expected | {"fetched_at": observed - timedelta(days=2)}))


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"abc", b"too-large", "text"])
async def test_stream_sends_read_only_subscription_and_bounds_packets(monkeypatch, body):
    class MockMarketData:
        async def authorize_feed(self):
            return SecretStr("wss://feed.upstox.com/path?code=fixture")

    class MockConnection:
        def __init__(self, address, **options):
            assert address.startswith("wss://feed.upstox.com/")
            assert options["max_size"] == 3
            assert options["proxy"] is None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return None

        async def send(self, payload):
            assert type(payload) is bytes
            request = json.loads(payload)
            assert request["method"] == "sub"
            assert request["data"] == {"mode": "full", "instrumentKeys": ["FIXTURE|A"]}

        async def recv(self):
            return body

    monkeypatch.setattr(stream, "_NoRedirectConnection", MockConnection)
    feed = stream.packets(
        MockMarketData(),
        ("FIXTURE|A",),
        instrument_limit=1,
        open_timeout=1,
        read_timeout=1,
        max_packet_bytes=3,
    )
    async with aclosing(feed):
        if body == b"abc":
            packet = await anext(feed)
            assert packet.body == b"abc" and packet.received_at.tzinfo is UTC
        else:
            with pytest.raises(UpstoxMarketDataError, match="invalid binary packet"):
                await anext(feed)
