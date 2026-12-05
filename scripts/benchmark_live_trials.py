"""Exercise the local live-trial capture lanes with a paced synthetic feed."""

from __future__ import annotations

import argparse
import asyncio
import json
import resource
import sys
from array import array
from collections.abc import AsyncGenerator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from math import ceil
from time import monotonic_ns, process_time
from uuid import UUID

from app.application.live.ingestion import PendingInput
from app.application.live.runtime import run_capture
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.quality import BookQuality, book_quality
from app.domain.live.quotes import QuoteField, QuotePatch, QuoteView

_PAYLOAD = b'{"fields":{"ask_price":"11","ask_units":65,"bid_price":"10","bid_units":65}}'
_KEYS = tuple(f"FIXTURE|OPTION_{i}" for i in range(4))
_DIGEST = sha256(_PAYLOAD).hexdigest()


def _latency(samples: array[int]) -> dict[str, float]:
    values = sorted(samples)
    return {
        name: round(values[ceil(len(values) * fraction) - 1] / 1_000_000, 3)
        for name, fraction in (
            ("p50_ms", 0.50),
            ("p95_ms", 0.95),
            ("p99_ms", 0.99),
            ("max_ms", 1.0),
        )
    }


async def benchmark(rate: int, seconds: int) -> dict[str, object]:
    cap = {200: 1800, 1000: 10}.get(rate, 0)
    if not 0 < seconds <= cap:
        raise ValueError("Use up to 1800 seconds at 200/s or 10 seconds at 1000/s")
    expected = rate * seconds
    journal_latency: array[int] = array("Q")
    evaluation_latency: array[int] = array("Q")
    reducer_duration: array[int] = array("Q")
    books: dict[str, QuoteView] = {}
    loop = asyncio.get_running_loop()
    started = loop.time()
    cpu_started = process_time()
    next_sequence = 0

    async def feed() -> AsyncGenerator[tuple[PendingInput, ...], None]:
        batch_size = rate // 100
        for offset in range(0, expected, batch_size):
            await asyncio.sleep(max(0, started + (offset + batch_size) / rate - loop.time()))
            at, ingress = datetime.now(UTC), monotonic_ns()
            yield tuple(
                PendingInput(
                    InputKind.QUOTE_PATCH,
                    InputOrigin.WS_UPDATE,
                    at,
                    ingress,
                    1,
                    _PAYLOAD,
                    instrument_key=_KEYS[i % len(_KEYS)],
                    quality=("FIXTURE_ONLY",),
                )
                for i in range(offset, offset + batch_size)
            )

    def append(batch: tuple[PendingInput, ...]) -> tuple[InputEnvelope, ...]:
        nonlocal next_sequence
        committed = []
        for item in batch:
            next_sequence += 1
            committed.append(
                InputEnvelope(
                    UUID(int=1),
                    UUID(int=2),
                    next_sequence,
                    item.kind,
                    item.instrument_key,
                    item.source_at,
                    item.observed_at,
                    item.observed_at,
                    item.ingress_monotonic_ns,
                    item.connection_generation,
                    item.origin,
                    _DIGEST,
                    json.loads(item.payload_json),
                    item.quality,
                )
            )
        finished = monotonic_ns()
        journal_latency.extend(finished - event.ingress_monotonic_ns for event in committed)
        return tuple(committed)

    def evaluate(event: InputEnvelope) -> None:
        began = monotonic_ns()
        key = event.instrument_key
        assert key is not None
        values = event.payload["fields"]
        patch = QuotePatch(
            key,
            event.received_at,
            event.origin,
            {
                QuoteField.BID_PRICE: Decimal(values["bid_price"]),
                QuoteField.ASK_PRICE: Decimal(values["ask_price"]),
                QuoteField.BID_UNITS: values["bid_units"],
                QuoteField.ASK_UNITS: values["ask_units"],
            },
        )
        view = books.get(key, QuoteView(key)).apply(patch, event.sequence)
        if book_quality(view.fields) is not BookQuality.READY:
            raise RuntimeError("Synthetic quote validation failed")
        books[key] = view
        finished = monotonic_ns()
        evaluation_latency.append(finished - event.ingress_monotonic_ns)
        reducer_duration.append(finished - began)

    with ThreadPoolExecutor(max_workers=1) as writer, ThreadPoolExecutor(max_workers=1) as reducer:
        async with asyncio.timeout(seconds + 10):
            await run_capture(
                feed(),
                append=append,
                evaluate=evaluate,
                journal_executor=writer,
                evaluation_executor=reducer,
                stop_requested=asyncio.Event(),
            )
    if not len(journal_latency) == len(evaluation_latency) == expected:
        raise RuntimeError("Synthetic benchmark did not process the complete input set")
    elapsed = loop.time() - started
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return {
        "scope": "SYNTHETIC_IN_MEMORY_CAPTURE_AND_BOOK_VALIDATION",
        "clock": "LOCAL_MONOTONIC",
        "target_updates_per_second": rate,
        "requested_seconds": seconds,
        "elapsed_seconds": round(elapsed, 3),
        "evaluated_updates": len(evaluation_latency),
        "effective_updates_per_second": round(expected / elapsed, 2),
        "process_cpu_seconds": round(process_time() - cpu_started, 3),
        "process_peak_rss_mib": round(rss / (1024**2 if sys.platform == "darwin" else 1024), 2),
        "journal_callback_latency": _latency(journal_latency),
        "evaluated_quote_latency": _latency(evaluation_latency),
        "reducer_duration": _latency(reducer_duration),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rate", type=int, required=True, choices=(200, 1000))
    parser.add_argument("--seconds", type=int, required=True)
    args = parser.parse_args()
    try:
        result = asyncio.run(benchmark(args.rate, args.seconds))
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
