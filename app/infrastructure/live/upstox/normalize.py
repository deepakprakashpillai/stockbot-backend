"""Translate a verified provider packet into journal payloads in receipt order."""

from collections.abc import AsyncGenerator

from app.application.live.ingestion import PendingInput
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.values import canonical_json
from app.infrastructure.live.upstox.decoder import decode_packet
from app.infrastructure.live.upstox.rest import UpstoxMarketData
from app.infrastructure.live.upstox.stream import FeedPacket, packets


async def market_inputs(
    market: UpstoxMarketData,
    keys: tuple[str, ...],
    *,
    instrument_limit: int,
    open_timeout: float,
    read_timeout: float,
    max_packet_bytes: int,
    connection_generation: int,
) -> AsyncGenerator[tuple[PendingInput, ...], None]:
    """Read one admitted subscription and yield normalized journal input batches."""
    stream = packets(
        market,
        keys,
        instrument_limit=instrument_limit,
        open_timeout=open_timeout,
        read_timeout=read_timeout,
        max_packet_bytes=max_packet_bytes,
    )
    allowed = frozenset(keys)
    try:
        async for packet in stream:
            yield normalize_packet(
                packet,
                allowed_keys=allowed,
                max_packet_bytes=max_packet_bytes,
                connection_generation=connection_generation,
            )
    finally:
        await stream.aclose()


def normalize_packet(
    packet: FeedPacket,
    *,
    allowed_keys: frozenset[str],
    max_packet_bytes: int,
    connection_generation: int,
) -> tuple[PendingInput, ...]:
    if not 1 <= connection_generation <= 2_147_483_647:
        raise ValueError("A provider connection requires a positive generation")
    decoded = decode_packet(packet, allowed_keys=allowed_keys, max_packet_bytes=max_packet_bytes)
    if decoded.segment_status:
        return (
            PendingInput(
                kind=InputKind.MARKET_STATUS,
                origin=InputOrigin.WS_UPDATE,
                observed_at=packet.received_at,
                ingress_monotonic_ns=packet.ingress_monotonic_ns,
                connection_generation=connection_generation,
                source_at=decoded.packet_at,
                payload_json=canonical_json({"segment_status": dict(decoded.segment_status)}),
            ),
        )
    return tuple(
        PendingInput(
            kind=InputKind.QUOTE_PATCH,
            origin=quote.origin,
            instrument_key=quote.instrument_key,
            observed_at=quote.received_at,
            ingress_monotonic_ns=packet.ingress_monotonic_ns,
            connection_generation=connection_generation,
            source_at=decoded.packet_at,
            payload_json=canonical_json(
                {"fields": quote.fields, "field_source_times": quote.source_times}
            ),
        )
        for quote in decoded.quotes
    )
