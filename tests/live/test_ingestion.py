import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event
from time import monotonic_ns
from uuid import uuid4

import pytest

from app.application.live.health import RuntimeProgress
from app.application.live.ingestion import (
    IngestionOverload,
    IngestionQueue,
    PendingInput,
    write_journal,
)
from app.application.live.runtime import run_capture
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin


def make_input(*, received_ns=None, body=b"{}"):
    return PendingInput(
        kind=InputKind.MARKET_STATUS,
        origin=InputOrigin.WS_UPDATE,
        observed_at=datetime(2026, 1, 1, tzinfo=UTC),
        ingress_monotonic_ns=monotonic_ns() if received_ns is None else received_ns,
        connection_generation=1,
        payload_json=body,
    )


@pytest.mark.asyncio
async def test_full_batches_preserve_packet_order_and_drain_on_close():
    queue = IngestionQueue()
    first = tuple(make_input(body=str(i).encode()) for i in range(100))
    last = make_input()
    queue.offer((*first, last))
    assert await asyncio.wait_for(queue.take_batch(), timeout=1) == first
    queue.close()
    assert await queue.take_batch() == (last,)
    assert await queue.take_batch() == ()


@pytest.mark.asyncio
async def test_low_volume_batch_flushes_at_receipt_deadline():
    queue = IngestionQueue()
    item = make_input()
    queue.offer((item,))
    assert await asyncio.wait_for(queue.take_batch(), timeout=1) == (item,)
    assert monotonic_ns() - item.ingress_monotonic_ns >= 25_000_000


@pytest.mark.asyncio
async def test_packet_rejection_is_atomic_under_count_byte_and_age_limits():
    queue = IngestionQueue(max_count=2, max_bytes=4)
    kept = make_input()
    queue.offer((kept,))
    with pytest.raises(IngestionOverload, match="count or byte"):
        queue.offer((make_input(), make_input()))
    with pytest.raises(IngestionOverload, match="count or byte"):
        queue.offer((make_input(body=b"123"),))
    with pytest.raises(IngestionOverload, match="age"):
        queue.offer((make_input(received_ns=monotonic_ns() - 2_000_000_000),))
    queue.close()
    assert await queue.take_batch() == (kept,)


@pytest.mark.asyncio
@pytest.mark.parametrize("commit_fails", [False, True])
async def test_writer_keeps_loop_responsive_and_only_delivers_confirmed_commits(commit_fails):
    queue = IngestionQueue()
    queue.offer((make_input(),))
    queue.close()
    released = Event()
    entered = asyncio.Event()
    loop = asyncio.get_running_loop()
    delivered = []

    def append(batch):
        assert len(batch) == 1
        loop.call_soon_threadsafe(entered.set)
        assert released.wait(2)
        if commit_fails:
            raise RuntimeError("commit failed")
        return ("committed",)

    async def deliver(batch):
        delivered.extend(batch)

    with ThreadPoolExecutor(max_workers=1) as executor:
        task = asyncio.create_task(write_journal(queue, append, deliver, executor=executor))
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            assert delivered == []
        finally:
            released.set()
        if commit_fails:
            with pytest.raises(RuntimeError, match="commit failed"):
                await task
            assert delivered == []
        else:
            await task
            assert delivered == ["committed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_with_backlog", [False, True])
async def test_capture_reads_and_journals_while_evaluation_is_busy(stop_with_backlog):
    stream_id, epoch_id = uuid4(), uuid4()
    second_commit = asyncio.Event()
    first_evaluation = asyncio.Event()
    unblock_evaluation = Event()
    observed = []
    sequence = 0
    loop = asyncio.get_running_loop()
    stop_requested = asyncio.Event()

    async def source():
        yield (make_input(),)
        await first_evaluation.wait()
        yield (make_input(),)

    def append(batch):
        nonlocal sequence
        assert len(batch) == 1
        event = batch[0]
        sequence += 1
        if sequence == 2:
            loop.call_soon_threadsafe(second_commit.set)
        return (
            InputEnvelope(
                stream_id=stream_id,
                runtime_epoch=epoch_id,
                sequence=sequence,
                kind=event.kind,
                origin=event.origin,
                instrument_key=None,
                source_at=None,
                received_at=event.observed_at,
                available_at=event.observed_at,
                ingress_monotonic_ns=event.ingress_monotonic_ns,
                connection_generation=1,
                content_hash="a" * 64,
                payload={},
                quality=(),
            ),
        )

    def evaluate(event):
        if event.sequence == 1:
            loop.call_soon_threadsafe(first_evaluation.set)
            assert unblock_evaluation.wait(2)
        observed.append(event.sequence)

    with (
        ThreadPoolExecutor(max_workers=1) as journal,
        ThreadPoolExecutor(max_workers=1) as evaluator,
    ):
        task = asyncio.create_task(
            run_capture(
                source(),
                append=append,
                evaluate=evaluate,
                journal_executor=journal,
                evaluation_executor=evaluator,
                stop_requested=stop_requested,
            )
        )
        try:
            await asyncio.wait_for(second_commit.wait(), timeout=1)
            assert observed == []
            if stop_with_backlog:
                stop_requested.set()
        finally:
            unblock_evaluation.set()
        await asyncio.wait_for(task, timeout=1)
    assert observed == ([1] if stop_with_backlog else [1, 2])


@pytest.mark.asyncio
async def test_stop_closes_source_and_flushes_journal_without_new_evaluation():
    stop = asyncio.Event()
    yielded = asyncio.Event()
    closed = asyncio.Event()
    progress = RuntimeProgress()
    batches = []

    async def source():
        try:
            yield (make_input(),)
            yielded.set()
            await asyncio.Future()
        finally:
            closed.set()

    def append(batch):
        batches.append(batch)
        return ()

    def evaluate(_event):
        pytest.fail("shutdown must not start a new evaluation")

    with (
        ThreadPoolExecutor(max_workers=1) as journal,
        ThreadPoolExecutor(max_workers=1) as evaluator,
    ):
        task = asyncio.create_task(
            run_capture(
                source(),
                append=append,
                evaluate=evaluate,
                journal_executor=journal,
                evaluation_executor=evaluator,
                stop_requested=stop,
                progress=progress,
            )
        )
        await asyncio.wait_for(yielded.wait(), timeout=1)
        stop.set()
        await asyncio.wait_for(task, timeout=1)
    assert closed.is_set()
    assert len(batches) == 1 and len(batches[0]) == 1
    assert not progress.transport_open
