"""Synthetic wire fixtures derived from the official Upstox contract."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.domain.live.events import InputOrigin
from app.domain.live.quotes import QuoteField, QuoteView
from app.infrastructure.live.upstox.decoder import _FEED_RESPONSE, decode_packet
from app.infrastructure.live.upstox.normalize import normalize_packet
from app.infrastructure.live.upstox.proto import MarketDataFeed_pb2 as proto
from app.infrastructure.live.upstox.quote_snapshot import rest_quote_patch
from app.infrastructure.live.upstox.rest import UpstoxMarketDataError
from app.infrastructure.live.upstox.stream import FeedPacket

_RECEIVED = datetime(2024, 1, 1, 4, tzinfo=UTC)
_UPSTOX_TIMESTAMP = 1_704_080_700_000


def decode(body, *, max_packet_bytes=4096):
    return decode_packet(
        FeedPacket(body, _RECEIVED, 10),
        allowed_keys=frozenset({"FIXTURE|INDEX", "FIXTURE|OPTION"}),
        max_packet_bytes=max_packet_bytes,
    )


def test_full_index_and_option_packets_use_official_schema_and_sort_by_key():
    message = proto.FeedResponse(type=proto.initial_feed, currentTs=_UPSTOX_TIMESTAMP)
    option = message.feeds["FIXTURE|OPTION"].fullFeed.marketFF
    option.marketLevel.bidAskQuote.add(bidP=99.5, askP=100.25, bidQ=20, askQ=30)
    option.vtt, option.oi = 700, 250
    index = message.feeds["FIXTURE|INDEX"].fullFeed.indexFF
    index.ltpc.ltp, index.ltpc.ltt = 22500.5, _UPSTOX_TIMESTAMP

    decoded = decode(message.SerializeToString())
    assert decoded.packet_at == datetime(2024, 1, 1, 3, 45, tzinfo=UTC)
    first, second = decoded.quotes
    assert [first.instrument_key, second.instrument_key] == ["FIXTURE|INDEX", "FIXTURE|OPTION"]
    assert first.origin == second.origin == InputOrigin.WS_INITIAL_SNAPSHOT
    assert first.fields == {
        QuoteField.LAST_PRICE: Decimal("22500.5"),
        QuoteField.LAST_TRADE_TIME: decoded.packet_at,
    }
    assert first.source_times == {QuoteField.LAST_PRICE: decoded.packet_at}
    assert second.fields == {
        QuoteField.BID_PRICE: Decimal("99.5"),
        QuoteField.ASK_PRICE: Decimal("100.25"),
        QuoteField.BID_UNITS: 20,
        QuoteField.ASK_UNITS: 30,
        QuoteField.VOLUME: 700,
        QuoteField.OPEN_INTEREST: Decimal("250"),
    }
    assert second.source_times == {}
    pending = normalize_packet(
        FeedPacket(message.SerializeToString(), _RECEIVED, 10),
        allowed_keys=frozenset({"FIXTURE|INDEX", "FIXTURE|OPTION"}),
        max_packet_bytes=4096,
        connection_generation=3,
    )
    assert [item.instrument_key for item in pending] == [
        first.instrument_key,
        second.instrument_key,
    ]
    assert all(
        item.connection_generation == 3 and item.ingress_monotonic_ns == 10 for item in pending
    )
    assert b'"bid_price":"99.5"' in pending[1].payload_json


def test_explicit_zero_unavailable_and_retained_are_distinct_on_the_wire():
    message = _FEED_RESPONSE(type=proto.live_feed, currentTs=_UPSTOX_TIMESTAMP)
    option = message.feeds["FIXTURE|OPTION"].fullFeed.marketFF
    option.marketLevel.bidAskQuote.add(bidP=0.0, askP=10.5, askQ=10)
    patch = decode(message.SerializeToString()).quotes[0]
    assert patch.origin == InputOrigin.WS_UPDATE
    assert patch.fields[QuoteField.BID_PRICE] == Decimal("0")
    assert patch.fields[QuoteField.BID_UNITS] is None
    view = QuoteView(patch.instrument_key).apply(patch, 1)
    option.ClearField("marketLevel")
    option.ltpc.ltp = 10.0
    patch = decode(message.SerializeToString()).quotes[0]
    assert QuoteField.ASK_PRICE not in patch.fields
    assert view.apply(patch, 2).fields[QuoteField.ASK_PRICE].sequence == 1


def test_status_is_distinct_from_quote_and_uses_documented_enum_values():
    message = proto.FeedResponse(type=proto.market_info, currentTs=_UPSTOX_TIMESTAMP)
    message.marketInfo.segmentStatus["NSE_FO"] = proto.NORMAL_OPEN
    decoded = decode(message.SerializeToString())
    assert decoded.segment_status == (("NSE_FO", "NORMAL_OPEN"),)
    assert decoded.quotes == ()


@pytest.mark.parametrize(
    ("body", "bound", "message"),
    [(b"\xff", 4096, "Malformed"), (b"1234", 3, "size limit"), (b"", 4096, "size limit")],
)
def test_rejects_bad_binary_before_producing_observations(body, bound, message):
    with pytest.raises(UpstoxMarketDataError, match=message):
        decode(body, max_packet_bytes=bound)


def test_unknown_packet_type_and_nonfinite_price_are_rejected():
    message = proto.FeedResponse(type=127, currentTs=_UPSTOX_TIMESTAMP)
    with pytest.raises(UpstoxMarketDataError, match="packet type"):
        decode(message.SerializeToString())
    message.type = proto.live_feed
    message.feeds["FIXTURE|INDEX"].fullFeed.indexFF.ltpc.ltp = float("nan")
    with pytest.raises(UpstoxMarketDataError, match="quote value"):
        decode(message.SerializeToString())


def test_binary_best_bid_and_ask_match_independently_normalized_rest_fixture():
    # Depth numbers follow the provider's documented V2 REST response example.
    rest = rest_quote_patch(
        {
            "instrument_token": "FIXTURE|OPTION",
            "depth": {
                "buy": [{"price": Decimal("52.05"), "quantity": 6917}],
                "sell": [{"price": Decimal("0"), "quantity": 0}],
            },
        },
        instrument_key="FIXTURE|OPTION",
        received_at=_RECEIVED,
    )
    wire = _FEED_RESPONSE(type=proto.initial_feed, currentTs=_UPSTOX_TIMESTAMP)
    wire.feeds["FIXTURE|OPTION"].fullFeed.marketFF.marketLevel.bidAskQuote.add(
        bidP=52.05, bidQ=6917, askP=0.0, askQ=0
    )
    snapshot = decode(wire.SerializeToString()).quotes[0]
    assert (
        rest.fields
        == snapshot.fields
        == {
            QuoteField.BID_PRICE: Decimal("52.05"),
            QuoteField.BID_UNITS: 6917,
            QuoteField.ASK_PRICE: Decimal("0"),
            QuoteField.ASK_UNITS: 0,
        }
    )
    assert rest.origin == InputOrigin.REST_SNAPSHOT
    assert snapshot.origin == InputOrigin.WS_INITIAL_SNAPSHOT
