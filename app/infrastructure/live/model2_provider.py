"""Journal the Upstox connection and causally available five-minute bars."""

import asyncio
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta
from time import monotonic_ns
from uuid import UUID

from app.application.live.ingestion import PendingInput
from app.application.live.warmup import completed_bar_inputs
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.values import canonical_json
from app.domain.model2.calendar import Model2Calendar
from app.domain.model2.market import BAR_INTERVAL, EXCHANGE_ZONE, exchange_time
from app.infrastructure.live.upstox.auth import UpstoxAuthenticationError
from app.infrastructure.live.upstox.rest import UpstoxMarketData, UpstoxMarketDataError


@dataclass(frozen=True)
class Subscription:
    trial_id: UUID
    calendar: Model2Calendar
    keys: tuple[str, ...]
    spot: str
    vix: str
    held_keys: tuple[str, ...]


def _slot(target: Subscription, now: datetime) -> tuple[str, datetime] | None:
    if now.date() == target.calendar.coverage_start and not target.held_keys:
        entry = datetime.combine(now.date(), time(15, 20), EXCHANGE_ZONE)
        for start in (entry, entry + BAR_INTERVAL):
            if start <= now < start + timedelta(minutes=1):
                return "ENTRY", entry
    if target.held_keys and time(9, 20) <= now.time() < time(15, 31):
        return "MONITOR", now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
    return None


async def _candles(
    market: UpstoxMarketData,
    target: Subscription,
    slot: tuple[str, datetime],
    generation: int,
) -> tuple[PendingInput, ...]:
    kind, end = slot
    keys = (
        (target.spot, target.vix)
        if kind == "ENTRY"
        else (target.spot, target.vix, *target.held_keys)
    )

    async def fetch(key: str) -> tuple[PendingInput, ...]:
        try:
            rows = await market.intraday_minutes(key, 5)
            earliest = end - 7 * BAR_INTERVAL if kind == "MONITOR" and key == target.vix else end
            return tuple(
                event
                for event in completed_bar_inputs(
                    rows,
                    instrument_key=key,
                    interval=BAR_INTERVAL,
                    received_at=datetime.now(UTC),
                    ingress_monotonic_ns=monotonic_ns(),
                    generation=generation,
                    warmup=False,
                )
                if event.source_at is not None and earliest <= event.source_at <= end
            )
        except (UpstoxMarketDataError, LiveDomainError):
            return ()

    events = tuple(
        event for batch in await asyncio.gather(*(fetch(key) for key in keys)) for event in batch
    )
    if kind == "ENTRY":
        return events if len(events) == len(keys) else ()
    return (
        *events,
        PendingInput(
            InputKind.TIMER,
            InputOrigin.SYSTEM,
            datetime.now(UTC),
            monotonic_ns(),
            generation,
            canonical_json({"purpose": "MONITOR_COMPLETE", "trial_id": str(target.trial_id)}),
            source_at=end,
        ),
    )


async def provider_source(
    market: Callable[[], UpstoxMarketData],
    subscription: Callable[[], Subscription | None],
    connect: Callable[[tuple[str, ...], int], AsyncGenerator[tuple[PendingInput, ...], None]],
) -> AsyncGenerator[tuple[PendingInput, ...], None]:
    generation = 0
    retry_at = next_check = candle_retry = 0.0
    loop = asyncio.get_running_loop()
    active: Subscription | None = None
    stream: AsyncGenerator[tuple[PendingInput, ...], None] | None = None
    packet: asyncio.Task[tuple[PendingInput, ...]] | None = None
    candles: asyncio.Task[tuple[PendingInput, ...]] | None = None
    requested: tuple[str, datetime] | None = None
    completed: tuple[str, datetime] | None = None

    async def close() -> None:
        nonlocal stream, packet, candles
        for task in (packet, candles):
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if stream is not None:
            await stream.aclose()
        stream, packet, candles = None, None, None

    try:
        while True:
            if loop.time() >= next_check:
                current = await asyncio.to_thread(subscription)
                next_check = loop.time() + 0.4
                now = exchange_time(datetime.now(UTC))
                if current and (
                    now.date()
                    not in (current.calendar.coverage_start, current.calendar.coverage_end)
                    or not time(9, 15) <= now.time() < time(15, 31)
                ):
                    current = None
                if active and (not current or current.trial_id != active.trial_id):
                    await close()
                active = current
                if active and stream is None and loop.time() >= retry_at:
                    generation += 1
                    stream = connect(active.keys, generation)
                    packet = asyncio.create_task(anext(stream))
                    completed = None
                slot = _slot(active, now) if active and stream is not None else None
                if (
                    active
                    and slot
                    and slot != completed
                    and candles is None
                    and loop.time() >= candle_retry
                ):
                    requested = slot
                    try:
                        reader = market()
                    except UpstoxAuthenticationError:
                        candle_retry = loop.time() + 5
                    else:
                        candles = asyncio.create_task(_candles(reader, active, slot, generation))
            tasks = {task for task in (packet, candles) if task is not None}
            wait = max(0, next_check - loop.time())
            if not tasks:
                await asyncio.sleep(wait)
                continue
            await asyncio.wait(tasks, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
            if packet and packet.done():
                try:
                    batch = packet.result()
                except (UpstoxAuthenticationError, UpstoxMarketDataError, StopAsyncIteration):
                    await close()
                    retry_at = loop.time() + 5
                    now = exchange_time(datetime.now(UTC))
                    if time(9, 15) <= now.time() < time(15, 30):
                        yield (
                            PendingInput(
                                InputKind.GAP,
                                InputOrigin.SYSTEM,
                                now,
                                monotonic_ns(),
                                generation,
                                canonical_json({"cause": "UPSTOX_FEED_INTERRUPTED"}),
                            ),
                        )
                    continue
                assert stream is not None
                packet = asyncio.create_task(anext(stream))
                if batch:
                    yield batch
            if candles and candles.done():
                bars = candles.result()
                candles = None
                if bars:
                    completed = requested
                    now, ingress = datetime.now(UTC), monotonic_ns()
                    yield tuple(
                        replace(bar, observed_at=now, ingress_monotonic_ns=ingress) for bar in bars
                    )
                else:
                    candle_retry = loop.time() + 2
    finally:
        await close()
