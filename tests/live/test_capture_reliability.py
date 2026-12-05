"""Controlled failure boundaries; these are not PostgreSQL or real-feed load evidence."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from time import monotonic_ns
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.exc import OperationalError

from app.application.live.health import RuntimeProgress
from app.application.live.ingestion import IngestionOverload, IngestionQueue, PendingInput
from app.application.live.ownership import CaptureGap, RuntimeLease
from app.application.live.recovery import ClockDiscontinuity
from app.application.live.runtime import run_capture
from app.db.repositories.live import RuntimeLeaseError
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.infrastructure.live import ownership_store


def packet(count=2):
    return tuple(
        PendingInput(
            InputKind.MARKET_STATUS,
            InputOrigin.WS_UPDATE,
            datetime.now(UTC),
            monotonic_ns(),
            1,
            b"{}",
        )
        for _ in range(count)
    )


def envelopes(batch, *, jump_clock=False):
    stream, epoch = uuid4(), uuid4()
    return tuple(
        InputEnvelope(
            stream,
            epoch,
            i + 1,
            row.kind,
            None,
            None,
            row.observed_at + (timedelta(seconds=60) if jump_clock and i else timedelta(0)),
            row.observed_at + (timedelta(seconds=60) if jump_clock and i else timedelta(0)),
            row.ingress_monotonic_ns,
            row.connection_generation,
            row.origin,
            "a" * 64,
            {},
            (),
        )
        for i, row in enumerate(batch)
    )


async def exercise(append, evaluate, progress=None, stop=None):
    async def source():
        yield packet()

    with (
        ThreadPoolExecutor(max_workers=1) as journal,
        ThreadPoolExecutor(max_workers=1) as evaluator,
    ):
        async with asyncio.timeout(2):
            await run_capture(
                source(),
                append=append,
                evaluate=evaluate,
                journal_executor=journal,
                evaluation_executor=evaluator,
                stop_requested=stop or asyncio.Event(),
                progress=progress,
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["commit", "evaluation"])
@pytest.mark.parametrize("fault", ["storage", "lease"])
async def test_shared_storage_or_lease_failure_stops_capture_without_evaluating_later_inputs(
    stage, fault
):
    error = (
        OperationalError("controlled write", {}, RuntimeError("controlled failure"))
        if fault == "storage"
        else RuntimeLeaseError("controlled lease loss")
    )
    seen = []

    def append(batch):
        if stage == "commit":
            raise error
        return envelopes(batch)

    def evaluate(event):
        seen.append(event.sequence)
        raise error

    with pytest.raises(ExceptionGroup) as caught:
        await exercise(append, evaluate)
    assert caught.value.subgroup(type(error)) is not None
    assert seen == ([] if stage == "commit" else [1])


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", ["count", "bytes", "age"])
async def test_rejected_evaluation_backlog_still_reports_the_successful_journal_commit(
    monkeypatch, budget
):
    field = {
        "count": "_EVALUATION_COUNT_LIMIT",
        "bytes": "_EVALUATION_BYTE_LIMIT",
        "age": "_EVALUATION_AGE_LIMIT_NS",
    }[budget]
    monkeypatch.setattr("app.application.live.runtime." + field, 1)
    progress, seen = RuntimeProgress(), []
    with pytest.raises(ExceptionGroup) as caught:
        await exercise(envelopes, lambda row: seen.append(row.sequence), progress)
    assert caught.value.subgroup(IngestionOverload) is not None
    assert progress.journal_sequence == 2 and progress.last_committed_at is not None
    assert progress.evaluation_sequence == 0 and seen == []


@pytest.mark.asyncio
async def test_wall_clock_jump_cannot_reach_the_second_strategy_evaluation():
    progress, seen = RuntimeProgress(), []
    with pytest.raises(ExceptionGroup) as caught:
        await exercise(
            lambda rows: envelopes(rows, jump_clock=True),
            lambda row: seen.append(row.sequence),
            progress,
        )
    assert caught.value.subgroup(ClockDiscontinuity) is not None
    assert seen == [1] and progress.evaluation_sequence == 1 and progress.journal_sequence == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_ns", [-1, 10001])
async def test_invalid_local_receipt_clock_rejects_the_whole_packet(monkeypatch, invalid_ns):
    monkeypatch.setattr("app.application.live.ingestion.monotonic_ns", lambda: 10000)
    queue = IngestionQueue()
    kept = PendingInput(
        InputKind.MARKET_STATUS, InputOrigin.WS_UPDATE, datetime.now(UTC), 9999, 1, b"{}"
    )
    queue.offer((kept,))
    invalid = PendingInput(
        InputKind.MARKET_STATUS, InputOrigin.WS_UPDATE, datetime.now(UTC), invalid_ns, 1, b"{}"
    )
    with pytest.raises(ClockDiscontinuity):
        queue.offer((kept, invalid))
    queue.close()
    assert await queue.take_batch() == (kept,)


@pytest.mark.parametrize("future", [False, True])
def test_clock_failure_gap_keeps_declared_time_without_a_future_interval_start(monkeypatch, future):
    now = datetime(2026, 11, 30, 10, tzinfo=UTC)
    declared = now + timedelta(seconds=60 if future else -60)
    lease = RuntimeLease(uuid4(), 1, uuid4(), uuid4())
    captured = []

    def append(session, **kwargs):
        captured.extend(kwargs["events"])
        return [SimpleNamespace(sequence=1)]

    monkeypatch.setattr(ownership_store, "append_inputs", append)
    session = MagicMock()
    ownership_store._record_gap(
        session,
        lease,
        SimpleNamespace(id=lease.stream, runtime_epoch=lease.epoch),
        CaptureGap("CLOCK_DISCONTINUITY", declared),
        now,
    )
    row = captured[0]
    assert row.payload["declared_started_at"] == declared.isoformat()
    assert datetime.fromisoformat(row.payload["started_at"]) == min(declared, now)
    interval = session.add.call_args.args[0]
    assert interval.started_at <= now


@pytest.mark.asyncio
async def test_shutdown_drains_committed_inputs_without_starting_overdue_evaluations(monkeypatch):
    monkeypatch.setattr("app.application.live.runtime._EVALUATION_AGE_LIMIT_NS", 1)
    stop, progress, seen = asyncio.Event(), RuntimeProgress(), []
    loop = asyncio.get_running_loop()

    def append(rows):
        committed = envelopes(rows)
        loop.call_soon_threadsafe(stop.set)
        return committed

    await exercise(append, lambda row: seen.append(row.sequence), progress, stop)
    assert progress.journal_sequence == 2 and progress.evaluation_sequence == 0 and seen == []
