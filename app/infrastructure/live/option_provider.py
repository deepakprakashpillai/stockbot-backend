"""One bounded provider connection shared by legacy and expanded paper sessions."""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from time import monotonic_ns
from uuid import UUID

from app.application.live.ingestion import PendingInput
from app.application.live.warmup import completed_bar_inputs
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.option_calendar import ScheduledKind
from app.domain.live.option_strategy import OptionModel
from app.domain.live.values import canonical_hash, canonical_json
from app.domain.model2.market import EXCHANGE_ZONE
from app.infrastructure.live.model2_provider import Subscription, _candles, _slot
from app.infrastructure.live.option_market_runtime import OptionSubscription
from app.infrastructure.live.upstox.auth import UpstoxAuthenticationError
from app.infrastructure.live.upstox.rest import UpstoxMarketData, UpstoxMarketDataError


async def entry_candles(
    market: UpstoxMarketData,
    key: str,
    end: datetime,
    generation: int,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    lookback: timedelta = timedelta(0),
) -> tuple[PendingInput, ...]:
    rows = await market.intraday_minutes(key, 5)
    return tuple(
        row
        for row in completed_bar_inputs(
            rows,
            instrument_key=key,
            interval=timedelta(minutes=5),
            received_at=clock(),
            ingress_monotonic_ns=monotonic_ns(),
            generation=generation,
            warmup=False,
        )
        if row.source_at is not None
        and end - lookback <= row.source_at <= end
        and (
            lookback == timedelta(0)
            or (
                row.source_at.astimezone(EXCHANGE_ZONE).date()
                == end.astimezone(EXCHANGE_ZONE).date()
                and row.source_at.astimezone(EXCHANGE_ZONE).time() >= time(9, 20)
            )
        )
    )


async def option_provider_source(
    market: Callable[[], UpstoxMarketData],
    legacy_subscription: Callable[[], Subscription | None],
    expanded_subscriptions: Callable[[], tuple[OptionSubscription, ...]],
    connect: Callable[[tuple[str, ...], int], AsyncGenerator[tuple[PendingInput, ...], None]],
    *,
    cap: int,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    refresh: Callable[[UpstoxMarketData], Awaitable[tuple[PendingInput, ...]]] | None = None,
) -> AsyncGenerator[tuple[PendingInput, ...], None]:
    if not 1 <= cap <= 1500:
        raise ValueError("A bounded full-feed subscription capacity is required")
    loop = asyncio.get_running_loop()
    next_check = retry_at = 0.0
    generation = 0
    active_keys: tuple[str, ...] = ()
    legacy_identity: UUID | None = None
    legacy_done: tuple[str, datetime] | None = None
    stream: AsyncGenerator[tuple[PendingInput, ...], None] | None = None
    packet: asyncio.Task[tuple[PendingInput, ...]] | None = None
    jobs: dict[tuple[str, datetime], asyncio.Task[tuple[PendingInput, ...]]] = {}
    job_retry: dict[tuple[str, datetime], float] = {}
    completed: set[tuple[str, datetime]] = set()
    blocked_signature: str | None = None
    refresh_task: asyncio.Task[tuple[PendingInput, ...]] | None = None
    refresh_at = 0.0

    async def refresh_preparation(reader: UpstoxMarketData) -> tuple[PendingInput, ...]:
        assert refresh is not None
        return await refresh(reader)

    async def close() -> None:
        nonlocal stream, packet
        tasks = [*jobs.values(), *([packet] if packet is not None else [])]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        jobs.clear()
        if stream is not None:
            await stream.aclose()
        stream, packet = None, None

    try:
        while True:
            if loop.time() >= next_check:
                if refresh is not None and refresh_task is None and loop.time() >= refresh_at:
                    try:
                        refresh_task = asyncio.create_task(refresh_preparation(market()))
                    except UpstoxAuthenticationError:
                        refresh_at = loop.time() + 60
                legacy, expanded = await asyncio.gather(
                    asyncio.to_thread(legacy_subscription),
                    asyncio.to_thread(expanded_subscriptions),
                )
                now = clock().astimezone(EXCHANGE_ZONE)
                next_check = loop.time() + 0.4
                if legacy and (
                    now.date() not in (legacy.calendar.coverage_start, legacy.calendar.coverage_end)
                    or not time(9, 15) <= now.time() < time(15, 31)
                ):
                    legacy = None
                keys = tuple(
                    sorted(
                        set(
                            (
                                *(legacy.keys if legacy else ()),
                                *(key for target in expanded for key in target.keys),
                            )
                        )
                    )
                )
                if expanded and len(keys) > cap:
                    signature = canonical_hash({"keys": keys, "cap": cap})
                    if signature != blocked_signature:
                        blocked_signature = signature
                        yield (
                            PendingInput(
                                InputKind.METADATA,
                                InputOrigin.SYSTEM,
                                clock(),
                                monotonic_ns(),
                                generation,
                                canonical_json(
                                    {
                                        "purpose": "OPTION_SUBSCRIPTION_BLOCKED",
                                        "required": len(keys),
                                        "cap": cap,
                                        "trial_ids": [str(target.trial_id) for target in expanded],
                                    }
                                ),
                            ),
                        )
                    # Keep the pre-existing Model 2 feed; expanded scopes receive
                    # an explicit blocker rather than a silently truncated set.
                    expanded = ()
                    keys = tuple(sorted(legacy.keys)) if legacy else ()
                else:
                    blocked_signature = None
                identity = legacy.trial_id if legacy else None
                if keys != active_keys or identity != legacy_identity:
                    await close()
                    active_keys, legacy_identity, legacy_done = keys, identity, None
                    completed.clear()
                    job_retry.clear()
                if keys and stream is None and loop.time() >= retry_at:
                    generation += 1
                    stream = connect(keys, generation)
                    packet = asyncio.create_task(anext(stream))
                if stream is not None:
                    slot = _slot(legacy, now) if legacy else None
                    if (
                        legacy
                        and slot
                        and slot != legacy_done
                        and ("LEGACY", slot[1]) not in jobs
                        and loop.time() >= job_retry.get(("LEGACY", slot[1]), 0)
                    ):
                        try:
                            reader = market()
                        except UpstoxAuthenticationError:
                            job_retry[("LEGACY", slot[1])] = loop.time() + 5
                        else:
                            jobs[("LEGACY", slot[1])] = asyncio.create_task(
                                _candles(reader, legacy, slot, generation)
                            )
                            legacy_done = slot
                    wanted = {
                        (key, action.at)
                        for target in expanded
                        for action in target.actions
                        if action.kind == ScheduledKind.ENTRY
                        and action.skip_reason is None
                        and action.at <= now < action.at + timedelta(seconds=60)
                        for key in (target.profile.spot_key, target.profile.vix_key)
                    }
                    # A resumed Model 5 retry still needs the original 09:15 open,
                    # not the retry candle's open. Refetch it in this capture stream.
                    wanted.update(
                        (key, action.at.replace(hour=9, minute=20))
                        for target in expanded
                        for action in target.actions
                        if action.model == OptionModel.MODEL5
                        and action.kind == ScheduledKind.ENTRY
                        and action.skip_reason is None
                        and action.at <= now < action.at + timedelta(seconds=60)
                        for key in (target.profile.spot_key, target.profile.vix_key)
                    )
                    end = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
                    monitors = {
                        ("MODEL2_VIX:" + target.profile.vix_key, end): target.profile.vix_key
                        for target in expanded
                        if target.held
                        and end.time() >= time(9, 20)
                        and any(action.model == OptionModel.MODEL2 for action in target.actions)
                    }
                    wanted.update(monitors)
                    for request in wanted - completed - jobs.keys():
                        if loop.time() >= job_retry.get(request, 0):
                            try:
                                reader = market()
                            except UpstoxAuthenticationError:
                                job_retry[request] = loop.time() + 5
                            else:
                                jobs[request] = asyncio.create_task(
                                    entry_candles(
                                        reader,
                                        monitors.get(request, request[0]),
                                        request[1],
                                        generation,
                                        clock=clock,
                                        lookback=timedelta(minutes=35)
                                        if request in monitors
                                        else timedelta(0),
                                    )
                                )
                # Provisional close references need REST only, after the socket's
                # market session has ended. They never become official settlement.
                closes = {
                    (target.profile.spot_key, target.settlement_close)
                    for target in expanded
                    if target.held
                    and target.settlement_close is not None
                    and target.settlement_close <= now
                }
                for request in closes - completed - jobs.keys():
                    if loop.time() >= job_retry.get(request, 0):
                        try:
                            reader = market()
                        except UpstoxAuthenticationError:
                            job_retry[request] = loop.time() + 5
                        else:
                            jobs[request] = asyncio.create_task(
                                entry_candles(
                                    reader, request[0], request[1], max(1, generation), clock=clock
                                )
                            )
            tasks = {
                *jobs.values(),
                *([packet] if packet is not None else []),
                *([refresh_task] if refresh_task is not None else []),
            }
            wait = max(0, next_check - loop.time())
            if not tasks:
                await asyncio.sleep(wait)
                continue
            await asyncio.wait(tasks, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
            if packet is not None and packet.done():
                try:
                    batch = packet.result()
                except (UpstoxAuthenticationError, UpstoxMarketDataError, StopAsyncIteration):
                    await close()
                    retry_at = loop.time() + 5
                    yield (
                        PendingInput(
                            InputKind.GAP,
                            InputOrigin.SYSTEM,
                            clock(),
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
            for request, task in tuple(jobs.items()):
                if not task.done():
                    continue
                del jobs[request]
                try:
                    bars = task.result()
                except (UpstoxMarketDataError, UpstoxAuthenticationError, LiveDomainError):
                    bars = ()
                if bars:
                    completed.add(request)
                    admitted, ingress = clock(), monotonic_ns()
                    yield tuple(
                        replace(bar, observed_at=admitted, ingress_monotonic_ns=ingress)
                        for bar in bars
                    )
                else:
                    job_retry[request] = loop.time() + 2
                    if request[0] == "LEGACY":
                        legacy_done = None
            if refresh_task is not None and refresh_task.done():
                prepared = refresh_task.result()
                refresh_task = None
                refresh_at = loop.time() + 60
                if prepared:
                    yield prepared
    finally:
        await close()
        if refresh_task is not None:
            refresh_task.cancel()
            await asyncio.gather(refresh_task, return_exceptions=True)
