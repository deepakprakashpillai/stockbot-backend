"""Decode Upstox V3 packets while retaining scalar wire presence."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory, wrappers_pb2
from google.protobuf.message import DecodeError

from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputOrigin
from app.domain.live.quotes import QuoteField, QuotePatch, QuoteValue
from app.infrastructure.live.upstox.metadata import utc_from_milliseconds
from app.infrastructure.live.upstox.proto import MarketDataFeed_pb2
from app.infrastructure.live.upstox.rest import UpstoxMarketDataError
from app.infrastructure.live.upstox.stream import FeedPacket

_FIELDS_WITH_PRESENCE = {
    "LTPC": ("ltp", "ltt"),
    "Quote": ("bidP", "askP", "bidQ", "askQ"),
    "MarketFullFeed": ("vtt", "oi"),
}


def _make_presence_reader() -> Any:
    """Add proto3 presence in a private descriptor pool without changing the wire schema."""
    schema = descriptor_pb2.FileDescriptorProto.FromString(
        MarketDataFeed_pb2.DESCRIPTOR.serialized_pb
    )
    for message in schema.message_type:
        for field in message.field:
            if field.name in _FIELDS_WITH_PRESENCE.get(message.name, ()):
                field.oneof_index = len(message.oneof_decl)
                message.oneof_decl.add(name=f"_{field.name}")
                field.proto3_optional = True
    pool = descriptor_pool.DescriptorPool()
    pool.AddSerializedFile(wrappers_pb2.DESCRIPTOR.serialized_pb)
    pool.Add(schema)
    return message_factory.GetMessageClass(
        pool.FindMessageTypeByName(f"{schema.package}.FeedResponse")
    )


_FEED_RESPONSE = _make_presence_reader()

_BOOK_FIELDS = (
    ("bidP", QuoteField.BID_PRICE),
    ("askP", QuoteField.ASK_PRICE),
    ("bidQ", QuoteField.BID_UNITS),
    ("askQ", QuoteField.ASK_UNITS),
)


@dataclass(frozen=True, slots=True)
class DecodedFeed:
    packet_at: datetime
    quotes: tuple[QuotePatch, ...] = ()
    segment_status: tuple[tuple[str, str], ...] = ()


def decode_packet(
    packet: FeedPacket, *, allowed_keys: frozenset[str], max_packet_bytes: int
) -> DecodedFeed:
    if not 1 <= len(packet.body) <= max_packet_bytes <= 1024 * 1024:
        raise UpstoxMarketDataError("Upstox packet is empty or exceeds its size limit")
    try:
        message = _FEED_RESPONSE.FromString(packet.body)
    except DecodeError:
        raise UpstoxMarketDataError("Malformed Upstox protobuf packet") from None
    packet_at = utc_from_milliseconds(message.currentTs)
    if message.type == MarketDataFeed_pb2.market_info:
        if message.feeds or not message.HasField("marketInfo"):
            raise UpstoxMarketDataError("Invalid Upstox market status packet")
        enum = MarketDataFeed_pb2.MarketStatus
        try:
            statuses = tuple(
                sorted(
                    (key, enum.Name(value))
                    for key, value in message.marketInfo.segmentStatus.items()
                )
            )
        except ValueError:
            raise UpstoxMarketDataError("Unknown Upstox segment status") from None
        if not statuses:
            raise UpstoxMarketDataError("Upstox market status has no segment observations")
        return DecodedFeed(packet_at, segment_status=statuses)
    if message.type not in (MarketDataFeed_pb2.initial_feed, MarketDataFeed_pb2.live_feed):
        raise UpstoxMarketDataError("Unknown Upstox feed packet type")
    if not message.feeds or message.HasField("marketInfo") or message.feeds.keys() - allowed_keys:
        raise UpstoxMarketDataError("Upstox feed has unexpected or missing instruments")
    origin = (
        InputOrigin.WS_INITIAL_SNAPSHOT
        if message.type == MarketDataFeed_pb2.initial_feed
        else InputOrigin.WS_UPDATE
    )
    try:
        quotes = tuple(
            _decode_quote(key, message.feeds[key], packet.received_at, origin)
            for key in sorted(message.feeds)
        )
    except LiveDomainError:
        raise UpstoxMarketDataError("Upstox sent an invalid quote value") from None
    return DecodedFeed(packet_at, quotes)


def _decode_quote(key: str, feed: Any, received_at: datetime, origin: InputOrigin) -> QuotePatch:
    if feed.WhichOneof("FeedUnion") != "fullFeed":
        raise UpstoxMarketDataError("Unexpected Upstox feed mode for a Full subscription")
    variant = feed.fullFeed.WhichOneof("FullFeedUnion")
    if variant not in ("marketFF", "indexFF"):
        raise UpstoxMarketDataError("Upstox Full feed has no recognized payload")
    data = getattr(feed.fullFeed, variant)
    fields: dict[QuoteField, QuoteValue] = {}
    source_times: dict[QuoteField, datetime] = {}
    if data.HasField("ltpc"):
        if data.ltpc.HasField("ltt"):
            trade_at = utc_from_milliseconds(data.ltpc.ltt) if data.ltpc.ltt else None
            fields[QuoteField.LAST_TRADE_TIME] = trade_at
            if trade_at is not None and data.ltpc.HasField("ltp"):
                source_times[QuoteField.LAST_PRICE] = trade_at
        if data.ltpc.HasField("ltp"):
            fields[QuoteField.LAST_PRICE] = Decimal(str(data.ltpc.ltp))
    if variant == "marketFF":
        if data.HasField("marketLevel"):
            levels = data.marketLevel.bidAskQuote
            if len(levels) > 5:
                raise UpstoxMarketDataError("Upstox Full packet exceeded five depth levels")
            # A new book replaces top-of-book fields as a group. An omitted scalar
            # in the new book is unavailable, never a retained quote from an old book.
            for wire_name, name in _BOOK_FIELDS:
                value = (
                    getattr(levels[0], wire_name)
                    if levels and levels[0].HasField(wire_name)
                    else None
                )
                fields[name] = Decimal(str(value)) if isinstance(value, float) else value
        if data.HasField("vtt"):
            fields[QuoteField.VOLUME] = data.vtt
        if data.HasField("oi"):
            fields[QuoteField.OPEN_INTEREST] = Decimal(str(data.oi))
    return QuotePatch(key, received_at, origin, fields, source_times)
