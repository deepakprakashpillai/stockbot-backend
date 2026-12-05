"""In-process capture and evaluation lanes with independent bounded backlogs."""

import asyncio
from collections.abc import AsyncGenerator, Callable
from concurrent.futures import Executor
from time import monotonic_ns

from app.application.live.health import RuntimeProgress
from app.application.live.ingestion import (
    IngestionOverload,
    IngestionQueue,
    PendingInput,
    write_journal,
)
from app.application.live.recovery import check_clock
from app.domain.live.events import InputEnvelope
from app.domain.live.values import canonical_json

_EVALUATION_COUNT_LIMIT = 4096
_EVALUATION_BYTE_LIMIT = 16 * 1024 * 1024
_EVALUATION_AGE_LIMIT_NS = 1_000_000_000


async def run_capture(
    source: AsyncGenerator[tuple[PendingInput, ...], None],
    *,
    append: Callable[[tuple[PendingInput, ...]], tuple[InputEnvelope, ...]],
    evaluate: Callable[[InputEnvelope], None],
    journal_executor: Executor,
    evaluation_executor: Executor,
    stop_requested: asyncio.Event,
    progress: RuntimeProgress | None = None,
) -> None:
    """Run the provider, journal and evaluator without crossing transaction boundaries."""
    loop = asyncio.get_running_loop()
    incoming = IngestionQueue()
    committed: asyncio.Queue[tuple[InputEnvelope, int] | None] = asyncio.Queue(
        maxsize=_EVALUATION_COUNT_LIMIT + 1
    )
    waiting_bytes = 0
    last_delivered = 0
    reader_finished = asyncio.Event()

    async def read() -> None:
        try:
            async for packet in source:
                if progress is not None:
                    progress.transport_open = True
                incoming.offer(packet)
        finally:
            try:
                await source.aclose()
            finally:
                incoming.close()
                reader_finished.set()
                if progress is not None:
                    progress.transport_open = False

    async def deliver(events: tuple[InputEnvelope, ...]) -> None:
        nonlocal waiting_bytes, last_delivered
        valid = []
        for event in events:
            if event.sequence <= last_delivered and event.system_event_key:
                continue
            if event.sequence <= last_delivered:
                raise RuntimeError("Journal delivered reordered provider input")
            valid.append(event)
            last_delivered = event.sequence
        events = tuple(valid)
        if events and progress is not None:
            # The transaction has already committed, even if the evaluation
            # backlog below rejects admission. Never report committed input as lost.
            progress.journal_sequence = events[-1].sequence
            progress.last_committed_at = events[-1].received_at
        if committed.qsize() + len(events) > _EVALUATION_COUNT_LIMIT:
            raise IngestionOverload("Evaluation queue exceeded its count budget")
        sizes = [
            len(canonical_json(event.payload))
            + len((event.instrument_key or "").encode())
            + len((event.system_event_key or "").encode())
            + sum(len(code.encode()) for code in event.quality)
            for event in events
        ]
        if waiting_bytes + sum(sizes) > _EVALUATION_BYTE_LIMIT:
            raise IngestionOverload("Evaluation queue exceeded its byte budget")
        for event, size in zip(events, sizes, strict=True):
            committed.put_nowait((event, size))
            waiting_bytes += size

    async def write() -> None:
        await write_journal(incoming, append, deliver, executor=journal_executor)
        committed.put_nowait(None)

    async def reduce() -> None:
        nonlocal waiting_bytes
        last_sequence = 0
        previous = None
        while entry := await committed.get():
            event, size = entry
            waiting_bytes -= size
            if stop_requested.is_set():
                continue  # Drain the journal during shutdown without starting new evaluations.
            if monotonic_ns() - event.ingress_monotonic_ns >= _EVALUATION_AGE_LIMIT_NS:
                raise IngestionOverload("Evaluation queue exceeded its age budget")
            if event.sequence <= last_sequence:
                raise RuntimeError("Evaluation inputs must be committed in sequence")
            if previous is not None:
                check_clock(previous, event)
            await loop.run_in_executor(evaluation_executor, evaluate, event)
            last_sequence = event.sequence
            previous = event
            if progress is not None:
                progress.observe(event)

    async def stop(reader: asyncio.Task[None]) -> None:
        stop_waiter = asyncio.create_task(stop_requested.wait())
        reader_waiter = asyncio.create_task(reader_finished.wait())
        try:
            await asyncio.wait((stop_waiter, reader_waiter), return_when=asyncio.FIRST_COMPLETED)
            if stop_requested.is_set():
                reader.cancel()
        finally:
            for waiter in (stop_waiter, reader_waiter):
                waiter.cancel()
            await asyncio.gather(stop_waiter, reader_waiter, return_exceptions=True)

    async with asyncio.TaskGroup() as tasks:
        reader = tasks.create_task(read())
        tasks.create_task(write())
        tasks.create_task(reduce())
        tasks.create_task(stop(reader))
