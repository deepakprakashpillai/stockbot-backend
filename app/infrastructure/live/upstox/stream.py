"""One read-only Upstox connection. Reconnection is owned by the runtime."""

import asyncio
import json
import logging
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic_ns
from uuid import uuid4

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from app.infrastructure.live.upstox.rest import (
    UpstoxMarketData,
    UpstoxMarketDataError,
    _instrument_key,
)


class _NoRedirectConnection(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        return exc


# WebSocket debug logging includes the handshake path and its one-time signature.
_HANDSHAKE_LOGGER = logging.Logger("stockbot.upstox.private-handshake", level=logging.CRITICAL + 1)


@dataclass(frozen=True, slots=True)
class FeedPacket:
    body: bytes
    received_at: datetime
    ingress_monotonic_ns: int


async def packets(
    market_data: UpstoxMarketData,
    keys: tuple[str, ...],
    *,
    instrument_limit: int,
    open_timeout: float,
    read_timeout: float,
    max_packet_bytes: int,
) -> AsyncGenerator[FeedPacket, None]:
    """Read bounded binary packets from an authorized, single-use feed address."""
    if not 1 <= len(keys) <= instrument_limit <= 1500 or len(keys) != len(set(keys)):
        raise ValueError("Invalid Upstox subscription size")
    if not (0 < open_timeout <= 60 and 0 < read_timeout <= 60):
        raise ValueError("Invalid Upstox stream timeout")
    if not 1 <= max_packet_bytes <= 1024 * 1024:
        raise ValueError("Invalid Upstox packet size limit")
    subscription = json.dumps(
        {
            "guid": str(uuid4()),
            "method": "sub",
            "data": {"mode": "full", "instrumentKeys": list(map(_instrument_key, keys))},
        },
        separators=(",", ":"),
    ).encode()
    address = await market_data.authorize_feed()
    try:
        async with _NoRedirectConnection(
            address.get_secret_value(),
            open_timeout=open_timeout,
            close_timeout=min(read_timeout, 5),
            max_size=max_packet_bytes,
            max_queue=4,
            proxy=None,
            compression=None,
            logger=_HANDSHAKE_LOGGER,
        ) as socket:
            async with asyncio.timeout(read_timeout):
                await socket.send(subscription)
            while True:
                async with asyncio.timeout(read_timeout):
                    body = await socket.recv()
                received, monotonic = datetime.now(UTC), monotonic_ns()
                if not isinstance(body, bytes) or not 1 <= len(body) <= max_packet_bytes:
                    raise UpstoxMarketDataError("Upstox sent an invalid binary packet")
                yield FeedPacket(body, received, monotonic)
    except (OSError, ValueError, TimeoutError, WebSocketException):
        raise UpstoxMarketDataError("Upstox feed connection ended or exceeded its limits") from None
