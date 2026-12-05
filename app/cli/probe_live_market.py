"""Bounded operator probe for inspecting Upstox field availability."""

import argparse
import asyncio
import json
from contextlib import aclosing
from datetime import UTC, datetime
from time import monotonic_ns
from typing import Any

import httpx

from app.application.live.feed_measurement import (
    BasketObservationMarker,
    BasketReadinessMeasurement,
    LegBookMeasurement,
    require_marker_coverage,
)
from app.core.config import get_settings
from app.domain.model2.models import Side
from app.infrastructure.live.upstox.auth import UpstoxAuthenticationError, read_bearer
from app.infrastructure.live.upstox.decoder import decode_packet
from app.infrastructure.live.upstox.rest import UpstoxMarketData, UpstoxMarketDataError
from app.infrastructure.live.upstox.stream import packets


async def _probe(
    keys: tuple[str, ...],
    duration: float,
    *,
    measure_books: bool = False,
    basket_legs: dict[str, tuple[Side, int]] | None = None,
    markers: tuple[BasketObservationMarker, ...] = (),
    require_open_status: bool = False,
) -> dict[str, Any]:
    settings = get_settings()
    if not settings.live_data_enabled:
        raise ValueError("LIVE_DATA_ENABLED must be set before a connection")
    cap = min(settings.live_max_instruments, 4)
    if measure_books:
        if len(keys) != 4 or len(set(keys)) != 4 or cap < 4 or not 0 < duration <= 1500:
            raise ValueError("Book measurement needs four distinct keys and at most 25 minutes")
    elif not 1 <= len(keys) <= cap or not 0 < duration <= 30:
        raise ValueError("Probe requires explicit keys and a duration of at most 30 seconds")
    if markers and (not measure_books or basket_legs is None or basket_legs.keys() != set(keys)):
        raise ValueError("Clock markers require a complete observation basket")
    started_at, started_ns = datetime.now(UTC), monotonic_ns()
    require_marker_coverage(markers, started_at, duration)
    bearer = read_bearer(settings.upstox_token_file)
    seen: dict[str, set[str]] = {key: set() for key in keys}
    books = {key: LegBookMeasurement(started_ns) for key in keys} if measure_books else {}
    readiness = (
        BasketReadinessMeasurement(
            basket_legs, markers, started_at, started_ns, market_open=not require_open_status
        )
        if basket_legs and markers
        else None
    )
    packet_count = 0
    interrupted = False
    market_open_at = None
    try:
        async with asyncio.timeout(duration):
            async with httpx.AsyncClient(trust_env=False) as client:
                reader = UpstoxMarketData(
                    client, bearer, settings.live_provider_read_timeout_seconds
                )
                feed = packets(
                    reader,
                    keys,
                    instrument_limit=cap,
                    open_timeout=settings.live_provider_open_timeout_seconds,
                    read_timeout=settings.live_provider_read_timeout_seconds,
                    max_packet_bytes=settings.live_provider_max_packet_bytes,
                )
                async with aclosing(feed):
                    async for packet in feed:
                        decoded = decode_packet(
                            packet,
                            allowed_keys=frozenset(keys),
                            max_packet_bytes=settings.live_provider_max_packet_bytes,
                        )
                        packet_count += 1
                        market_status = dict(decoded.segment_status).get("NSE_FO")
                        if readiness is not None:
                            readiness.observe(
                                decoded.quotes, packet.ingress_monotonic_ns, market_status
                            )
                        if require_open_status and readiness is not None:
                            if not readiness.market_open:
                                continue
                            if market_open_at is None:
                                market_open_at = packet.received_at.isoformat()
                        for patch in decoded.quotes:
                            seen[patch.instrument_key].update(
                                name.value
                                for name, value in patch.fields.items()
                                if value is not None
                            )
                            if measure_books:
                                books[patch.instrument_key].observe(
                                    patch, packet.ingress_monotonic_ns
                                )
    except TimeoutError:
        pass
    except UpstoxMarketDataError:
        if not measure_books:
            raise
        interrupted = True
    result: dict[str, Any] = {
        "status": "OBSERVED" if any(seen.values()) else "NO_QUOTE_OBSERVED",
        "decoder": "upstox-v3-protobuf",
        "instrument_count": len(seen),
        "packets": packet_count,
        "fields": {key: sorted(fields) for key, fields in seen.items()},
    }
    if measure_books:
        ended_ns = monotonic_ns()
        elapsed = (ended_ns - started_ns) / 1_000_000_000
        complete = all(
            book.spreads_points and book.bid_quantities and book.ask_quantities
            for book in books.values()
        )
        status = "MEASURED" if complete else "INCOMPLETE_BOOK_COVERAGE"
        if interrupted or elapsed < duration:
            status = "MEASUREMENT_INTERRUPTED"
        result.update(
            status=status,
            measurement_started_at=started_at.isoformat(),
            requested_seconds=duration,
            elapsed_seconds=round(elapsed, 3),
            clock="LOCAL_MONOTONIC_RECEIPT",
            legs={key: book.report(elapsed) for key, book in books.items()},
        )
        if readiness is not None:
            result["basket_readiness"] = {
                "basis": "PINNED_BOOKS_AT_CLOCK_MARKERS",
                "provisional_max_quote_age_seconds": 30,
                "markers": readiness.report(ended_ns),
            }
        if require_open_status:
            result["first_normal_open_received_at"] = market_open_at
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connect", action="store_true")
    parser.add_argument("--instrument", action="append", default=[])
    parser.add_argument("--duration", type=float, default=10)
    parser.add_argument("--measure-books", action="store_true", help="Measure four option books")
    args = parser.parse_args()
    if not args.connect:
        print(json.dumps({"status": "OFFLINE", "decoder": "upstox-v3-protobuf"}))
        return 0
    try:
        result = asyncio.run(
            _probe(tuple(args.instrument), args.duration, measure_books=args.measure_books)
        )
    except UpstoxAuthenticationError:
        print(json.dumps({"status": "AUTH_FAILED"}))
        return 1
    except (ValueError, UpstoxMarketDataError):
        print(json.dumps({"status": "PROBE_FAILED"}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in {"OBSERVED", "MEASURED"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
