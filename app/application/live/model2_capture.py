"""Merge journal timers with Model 2 market inputs on the bounded capture lane."""

import asyncio
from collections.abc import AsyncGenerator, Callable
from dataclasses import replace
from datetime import UTC, datetime
from time import monotonic_ns

from app.application.live.ingestion import PendingInput


async def timed_model2_source(
    market: AsyncGenerator[tuple[PendingInput, ...], None],
    due_timers: Callable[[], tuple[PendingInput, ...]],
    *,
    poll_seconds: float = 0.1,
) -> AsyncGenerator[tuple[PendingInput, ...], None]:
    """Poll for journal timers even when market data is continuously arriving."""
    if poll_seconds <= 0:
        raise ValueError("The Model 2 timer poll interval must be positive")
    loop = asyncio.get_running_loop()
    next_poll = loop.time()
    provider = asyncio.create_task(anext(market))
    try:
        while True:
            await asyncio.wait((provider,), timeout=max(0, next_poll - loop.time()))
            timers: tuple[PendingInput, ...] = ()
            if loop.time() >= next_poll:
                # Read persisted state off the ingestion loop. Timestamp timer
                # admission on return so a packet already received stays first.
                scheduled = await asyncio.to_thread(due_timers)
                now, ingress = datetime.now(UTC), monotonic_ns()
                timers = tuple(
                    replace(timer, observed_at=now, ingress_monotonic_ns=ingress)
                    for timer in scheduled
                )
                next_poll = loop.time() + poll_seconds
            if provider.done():
                try:
                    packet = provider.result()
                except StopAsyncIteration:
                    return
                provider = asyncio.create_task(anext(market))
                if packet:
                    yield (*packet, *timers)
                    continue
            if timers:
                yield timers
    finally:
        provider.cancel()
        await asyncio.gather(provider, return_exceptions=True)
        await market.aclose()
