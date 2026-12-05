"""Exercise real WebSocket receipt, decoding and the fenced PostgreSQL journal."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from websockets.asyncio.server import serve

from app.application.live.health import RuntimeProgress
from app.application.live.runtime import run_capture
from app.db.models.live import LiveInputEvent, LiveRuntimeControl, LiveStream
from app.db.repositories.live import acquire_runtime, list_inputs
from app.domain.live.events import InputKind, InputOrigin
from app.infrastructure.live.input_store import PostgresInputStore
from app.infrastructure.live.upstox.normalize import market_inputs
from app.infrastructure.live.upstox.proto import MarketDataFeed_pb2 as proto
from app.infrastructure.live.upstox.rest import UpstoxMarketData


@pytest.mark.asyncio
async def test_loopback_provider_frames_are_committed_before_evaluation(
    postgres_factory, monkeypatch
):
    now = datetime.now(UTC)
    owner, stream, epoch = uuid4(), uuid4(), uuid4()
    with postgres_factory.begin() as session:
        session.add(LiveRuntimeControl(id="primary", status="DISABLED"))
        session.add(
            LiveStream(
                id=stream,
                provider="upstox",
                runtime_epoch=epoch,
                started_at=now,
                decoder_digest="a" * 64,
                config_hash="b" * 64,
                metadata_hash="c" * 64,
                gap_summary={},
            )
        )
        session.flush()
        fence = acquire_runtime(session, owner, timedelta(seconds=15))
    store = PostgresInputStore(
        postgres_factory, owner=owner, fence=fence, stream=stream, epoch=epoch
    )
    key = "FIXTURE|INDEX"
    timestamp = int(now.timestamp() * 1000)
    status = proto.FeedResponse(type=proto.market_info, currentTs=timestamp)
    status.marketInfo.segmentStatus["NSE_FO"] = proto.NORMAL_OPEN
    initial = proto.FeedResponse(type=proto.initial_feed, currentTs=timestamp)
    initial.feeds[key].fullFeed.indexFF.ltpc.ltp = 100.0
    update = proto.FeedResponse(type=proto.live_feed, currentTs=timestamp)
    update.feeds[key].fullFeed.indexFF.ltpc.ltp = 101.25
    subscriptions = []

    async def feed(socket):
        subscriptions.append(json.loads(await socket.recv()))
        for packet in (status, initial, update):
            await socket.send(packet.SerializeToString())
        await socket.wait_closed()

    loop = asyncio.get_running_loop()
    stop, progress = asyncio.Event(), RuntimeProgress()
    evaluated = []

    def evaluate(event):
        with postgres_factory() as observer:
            stored = observer.get(LiveInputEvent, event.sequence)
            assert stored is not None and stored.content_hash == event.content_hash
        evaluated.append(event)
        if len(evaluated) == 3:
            loop.call_soon_threadsafe(stop.set)

    async with (
        serve(feed, "127.0.0.1", 0) as server,
        httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: pytest.fail("No external request is expected"))
        ) as http,
    ):

        async def authorize(_):
            return SecretStr(f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}")

        monkeypatch.setattr(UpstoxMarketData, "authorize_feed", authorize)
        inputs = market_inputs(
            UpstoxMarketData(http, SecretStr("synthetic"), timeout=1),
            (key,),
            instrument_limit=1,
            open_timeout=2,
            read_timeout=2,
            max_packet_bytes=4096,
            connection_generation=1,
        )
        with (
            ThreadPoolExecutor(max_workers=1) as journal,
            ThreadPoolExecutor(max_workers=1) as evaluation,
        ):
            await asyncio.wait_for(
                run_capture(
                    inputs,
                    append=store.append,
                    evaluate=evaluate,
                    journal_executor=journal,
                    evaluation_executor=evaluation,
                    stop_requested=stop,
                    progress=progress,
                ),
                timeout=5,
            )

    assert len(subscriptions) == 1 and subscriptions[0]["method"] == "sub"
    assert subscriptions[0]["data"] == {"mode": "full", "instrumentKeys": [key]}
    assert [event.kind for event in evaluated] == [
        InputKind.MARKET_STATUS,
        InputKind.QUOTE_PATCH,
        InputKind.QUOTE_PATCH,
    ]
    assert [event.origin for event in evaluated] == [
        InputOrigin.WS_UPDATE,
        InputOrigin.WS_INITIAL_SNAPSHOT,
        InputOrigin.WS_UPDATE,
    ]
    assert [event.payload["fields"]["last_price"] for event in evaluated[1:]] == ["100.0", "101.25"]
    with postgres_factory() as session:
        assert [
            row.sequence for row in list_inputs(session, stream_id=stream, after=0, limit=10)
        ] == [event.sequence for event in evaluated]
    assert (
        progress.market_status_seen
        and progress.initial_snapshot_seen
        and not progress.transport_open
    )
    assert progress.journal_sequence == progress.evaluation_sequence == evaluated[-1].sequence
