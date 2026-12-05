"""Dedicated StockBOT Upstox paper runtime and isolated fixture mode."""

import argparse
import asyncio
import json
import os
import signal
from collections.abc import AsyncGenerator, Callable
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from shutil import disk_usage
from time import monotonic_ns

import httpx
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from app.application.live.health import RuntimeProgress
from app.application.live.ingestion import IngestionOverload, PendingInput
from app.application.live.model2_capture import timed_model2_source
from app.application.live.ownership import HEARTBEAT_INTERVAL, CaptureGap, RuntimeLease
from app.application.live.recovery import ClockDiscontinuity
from app.application.live.runtime import run_capture
from app.core.config import get_settings
from app.db.models.live import LiveInputEvent
from app.db.repositories.live import RuntimeLeaseError
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.values import canonical_hash, canonical_json
from app.infrastructure.live.control_store import apply_fixture_barrier, control_input
from app.infrastructure.live.evaluation_store import evaluate_fixture_input
from app.infrastructure.live.fixture_feed import FixtureScenario
from app.infrastructure.live.input_store import PostgresInputStore
from app.infrastructure.live.model2_dispatch import Model2Dispatch
from app.infrastructure.live.model2_runtime import DECODER_DIGEST, Model2Runtime
from app.infrastructure.live.option_market_runtime import OptionMarketRuntime
from app.infrastructure.live.option_provider import option_provider_source
from app.infrastructure.live.option_runtime import OptionRuntime
from app.infrastructure.live.ownership_store import PostgresOwnership
from app.infrastructure.live.upstox.auth import UpstoxAuthenticationError, read_bearer
from app.infrastructure.live.upstox.normalize import market_inputs
from app.infrastructure.live.upstox.rest import UpstoxMarketData
from app.infrastructure.live.watchdog import notify


async def run_model2_stream(
    market: AsyncGenerator[tuple[PendingInput, ...], None],
    *,
    dispatch: Model2Dispatch,
    store: PostgresInputStore,
    evaluate_strategy_or_control: Callable[[InputEnvelope], None],
    journal_executor: Executor,
    evaluation_executor: Executor,
    stop_requested: asyncio.Event,
    progress: RuntimeProgress,
) -> None:
    """Run the admitted Model 2 stream on the service's normal journal lane."""

    def evaluate(event: InputEnvelope) -> None:
        notify("reduce-start")
        try:
            if not dispatch.evaluate(event):
                evaluate_strategy_or_control(event)
        finally:
            notify("reduce-end")

    def append(batch: tuple[PendingInput, ...]) -> tuple[InputEnvelope, ...]:
        confirmed = store.append(batch)
        notify("journal")
        return confirmed

    await run_capture(
        timed_model2_source(market, dispatch.due),
        append=append,
        evaluate=evaluate,
        journal_executor=journal_executor,
        evaluation_executor=evaluation_executor,
        stop_requested=stop_requested,
        progress=progress,
    )


def _check_space(path: Path) -> None:
    usage = disk_usage(path)
    if usage.free < max(2 * 1024**3, usage.total // 10):
        raise RuntimeError("Runtime storage is below the capture free-space budget")


async def _fixture_feed(hold: bool) -> AsyncGenerator[tuple[PendingInput, ...], None]:
    for kind, payload in (
        (InputKind.MARKET_STATUS, {"segment_status": {"FIXTURE": "NORMAL_OPEN"}}),
        (InputKind.QUOTE_PATCH, {"fields": {"last_price": "10"}, "field_source_times": {}}),
    ):
        is_quote = kind is InputKind.QUOTE_PATCH
        yield (
            PendingInput(
                kind=kind,
                origin=InputOrigin.WS_INITIAL_SNAPSHOT if is_quote else InputOrigin.WS_UPDATE,
                observed_at=datetime.now(UTC),
                ingress_monotonic_ns=monotonic_ns(),
                connection_generation=1,
                instrument_key="FIXTURE|INDEX" if is_quote else None,
                payload_json=canonical_json(payload),
                quality=("FIXTURE_ONLY",),
            ),
        )
    if hold:
        await asyncio.Event().wait()


async def _heartbeat(
    ownership: PostgresOwnership,
    lease: RuntimeLease,
    done: asyncio.Event,
    progress: RuntimeProgress,
) -> None:
    while not done.is_set():
        try:
            async with asyncio.timeout(HEARTBEAT_INTERVAL):
                await done.wait()
        except TimeoutError:
            if not await asyncio.to_thread(ownership.renew, lease):
                raise RuntimeLeaseError("Capture lease was lost") from None
            progress.heartbeat_count += 1
            notify("heartbeat")


async def _complete(
    ownership: PostgresOwnership,
    lease: RuntimeLease,
    reason: str,
    gap: CaptureGap | None,
) -> bool:
    deadline = asyncio.get_running_loop().time() + 3
    while True:
        try:
            await asyncio.to_thread(ownership.finish, lease, reason, gap)
            return True
        except RuntimeLeaseError:
            return False  # The next owner records recovery for the abandoned stream.
        except SQLAlchemyError:
            if asyncio.get_running_loop().time() >= deadline:
                return False
            await asyncio.sleep(0.2)


async def _run_fixture(database_url: str, *, hold: bool) -> int:
    return await _run(database_url, fixture=True, hold=hold)


async def _run(database_url: str, *, fixture: bool, hold: bool) -> int:
    engine = create_engine(
        database_url,
        pool_pre_ping=True,
        pool_timeout=2,
        connect_args={
            "connect_timeout": 2,
            "options": "-c statement_timeout=1800 -c lock_timeout=1000",
        },
    )
    factory = sessionmaker(engine, autoflush=False, expire_on_commit=False)
    ownership = PostgresOwnership(factory)
    loop = asyncio.get_running_loop()
    shutdown, completed = asyncio.Event(), asyncio.Event()
    progress = RuntimeProgress()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, shutdown.set)

    def storage_probe() -> tuple[Path, int]:
        with engine.connect() as connection:
            pg_volume = Path(connection.execute(text("SHOW data_directory")).scalar_one())
            journal_size = int(
                connection.execute(
                    text("SELECT pg_total_relation_size('live_input_events')")
                ).scalar_one()
            )
        return pg_volume, journal_size

    try:
        volume, bytes_before = await asyncio.to_thread(storage_probe)
        _check_space(get_settings().storage_root.resolve().parent)
        # Fixture mode supports a local or Docker PostgreSQL server. A container
        # data path isn't a host mount path, so report it as unmeasured.
        volume_measured = volume.is_dir()
        if volume_measured:
            _check_space(volume)
        lease = await asyncio.to_thread(
            ownership.start,
            decoder_digest=canonical_hash("fixture-decoder-l3") if fixture else DECODER_DIGEST,
            config_hash=canonical_hash({"fixture_only": fixture}),
            metadata_hash=canonical_hash(
                {"fixture_only": fixture, "per_trial_manifest": not fixture}
            ),
        )
        store = PostgresInputStore(
            factory, owner=lease.owner, fence=lease.fence, stream=lease.stream, epoch=lease.epoch
        )
        reason, gap = "STREAM_FINISHED", None
        gap_start = datetime.now(UTC)
        scenario = FixtureScenario(factory, lease)

        notify("heartbeat")

        def evaluate(event: InputEnvelope) -> None:
            notify("reduce-start")
            try:
                if event.kind == InputKind.COMMAND_BARRIER:
                    apply_fixture_barrier(factory, lease, event)
                else:
                    evaluate_fixture_input(factory, lease, event)
            finally:
                notify("reduce-end")

        def append(batch: tuple[PendingInput, ...]) -> tuple[InputEnvelope, ...]:
            confirmed = store.append(batch)
            notify("journal")
            return confirmed

        async def source() -> AsyncGenerator[tuple[PendingInput, ...], None]:
            async for packet in _fixture_feed(False):
                yield packet
            while hold:
                command = await asyncio.to_thread(control_input, factory, lease)
                if command is not None:
                    yield (command,)
                else:
                    packet = await asyncio.to_thread(scenario.next)
                    if packet:
                        yield packet
                await asyncio.sleep(0.25)

        async def capture(journal: ThreadPoolExecutor, evaluation: ThreadPoolExecutor) -> None:
            try:
                events = source()
                evaluator = evaluate
                if not fixture:
                    settings = get_settings()
                    runtime = Model2Runtime(factory, lease)
                    option_market = OptionMarketRuntime(
                        factory, lease, cap=settings.option_max_instruments
                    )
                    option_runtime = OptionRuntime(factory, lease, market=option_market)

                    async def live_events() -> AsyncGenerator[tuple[PendingInput, ...], None]:
                        async with httpx.AsyncClient(
                            trust_env=False, follow_redirects=False
                        ) as client:

                            def reader() -> UpstoxMarketData:
                                return UpstoxMarketData(
                                    client,
                                    read_bearer(settings.upstox_token_file),
                                    settings.live_provider_read_timeout_seconds,
                                )

                            async def connect(
                                keys: tuple[str, ...], generation: int
                            ) -> AsyncGenerator[tuple[PendingInput, ...], None]:
                                feed = reader()
                                async for batch in market_inputs(
                                    feed,
                                    keys,
                                    instrument_limit=max(
                                        settings.live_max_instruments,
                                        settings.option_max_instruments,
                                    ),
                                    open_timeout=settings.live_provider_open_timeout_seconds,
                                    read_timeout=settings.live_provider_read_timeout_seconds,
                                    max_packet_bytes=settings.live_provider_max_packet_bytes,
                                    connection_generation=generation,
                                ):
                                    yield batch

                            async for batch in timed_model2_source(
                                option_provider_source(
                                    reader,
                                    runtime.subscription,
                                    option_market.subscriptions,
                                    connect,
                                    cap=settings.option_max_instruments,
                                    refresh=option_market.refresh,
                                ),
                                lambda: (
                                    *runtime.due(),
                                    *option_market.due(),
                                    *option_runtime.due(),
                                ),
                            ):
                                yield batch

                    def evaluate_model2(event: InputEnvelope) -> None:
                        notify("reduce-start")
                        try:
                            if not option_runtime.evaluate(event):
                                runtime.evaluate(event)
                        finally:
                            notify("reduce-end")

                    events = live_events()
                    evaluator = evaluate_model2
                await run_capture(
                    events,
                    append=append,
                    evaluate=evaluator,
                    journal_executor=journal,
                    evaluation_executor=evaluation,
                    stop_requested=shutdown,
                    progress=progress,
                )
            finally:
                completed.set()

        with (
            ThreadPoolExecutor(max_workers=1) as journal,
            ThreadPoolExecutor(max_workers=1) as evaluation,
        ):
            try:
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(capture(journal, evaluation))
                    tasks.create_task(_heartbeat(ownership, lease, completed, progress))
            except ExceptionGroup as errors:
                if errors.subgroup(RuntimeLeaseError):
                    reason = "LEASE_LOST"
                elif errors.subgroup(IngestionOverload):
                    reason = "OVERLOADED"
                elif errors.subgroup(ClockDiscontinuity):
                    reason = "CLOCK_DISCONTINUITY"
                elif errors.subgroup(SQLAlchemyError):
                    reason = "DATABASE_UNAVAILABLE"
                else:
                    reason = "CAPTURE_FAILED"
                gap = CaptureGap(reason, progress.last_committed_at or gap_start)
            else:
                if shutdown.is_set():
                    reason = "OPERATOR_SHUTDOWN"
                    gap = CaptureGap(reason, progress.last_committed_at or gap_start)

        finalized = await _complete(ownership, lease, reason, gap)

        def journal_evidence() -> tuple[int, int]:
            with engine.connect() as connection:
                count = len(
                    connection.scalars(
                        select(LiveInputEvent.sequence)
                        .where(LiveInputEvent.stream_id == lease.stream)
                        .limit(4)
                    ).all()
                )
            return count, storage_probe()[1]

        if finalized:
            count, bytes_after = await asyncio.to_thread(journal_evidence)
        else:
            count, bytes_after = 0, bytes_before
        print(
            json.dumps(
                {
                    "status": reason,
                    "fixture_only": fixture,
                    "finalized": finalized,
                    "stream_id": str(lease.stream),
                    "journal_rows": count,
                    "journal_allocated_growth_bytes": bytes_after - bytes_before,
                    "postgres_volume_measured": volume_measured,
                    "progress": asdict(progress),
                },
                default=str,
                sort_keys=True,
            ),
            flush=True,
        )
        return 0 if finalized and reason in {"STREAM_FINISHED", "OPERATOR_SHUTDOWN"} else 1
    finally:
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(signum)
        await asyncio.to_thread(engine.dispose)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--fixture", action="store_true", help="Run against a migrated test database"
    )
    parser.add_argument("--hold", action="store_true", help="Wait for SIGTERM after fixture input")
    args = parser.parse_args()
    settings = get_settings()
    if not args.fixture:
        if not settings.live_data_enabled:
            print(json.dumps({"status": "DISABLED"}))
            return 0
        if not settings.live_paper_enabled:
            print(json.dumps({"status": "PAPER_DISABLED"}))
            return 1
        try:
            read_bearer(settings.upstox_token_file)
        except UpstoxAuthenticationError:
            print(json.dumps({"status": "UPSTOX_TOKEN_UNAVAILABLE", "fixture_only": False}))
            return 1
        try:
            return asyncio.run(_run(settings.database_url, fixture=False, hold=True))
        except (RuntimeError, SQLAlchemyError):
            print(json.dumps({"status": "STARTUP_FAILED", "fixture_only": False}))
            return 1
    database_url = os.environ.get("STOCKBOT_TEST_DATABASE_URL")
    if settings.environment != "test" or not database_url:
        print(json.dumps({"status": "FIXTURE_REQUIRES_TEST_DATABASE"}))
        return 1
    try:
        return asyncio.run(_run_fixture(database_url, hold=args.hold))
    except (RuntimeError, SQLAlchemyError):
        print(json.dumps({"status": "STARTUP_FAILED", "fixture_only": True}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
