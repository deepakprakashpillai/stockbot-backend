"""Synthetic loopback upstream and continuous Model 2 runtime for the UI test app."""

import asyncio
import json
import math
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import monotonic_ns
from uuid import uuid4

from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.application.live.model2_admission import SPOT, VIX
from app.cli.prepare_model2_paper import persist_setup
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.metadata import InstrumentRequirement
from app.domain.live.values import canonical_json
from app.infrastructure.live.input_store import PostgresInputStore
from app.infrastructure.live.model2_runtime import DECODER_DIGEST, Model2Runtime
from app.infrastructure.live.ownership_store import PostgresOwnership
from app.infrastructure.live.upstox.metadata import DatedInstrument
from app.infrastructure.live.upstox.normalize import normalize_packet
from app.infrastructure.live.upstox.proto import MarketDataFeed_pb2 as pb
from app.infrastructure.live.upstox.stream import packets
from scripts.verify_model2_http_lifecycle import ENTRY_AT, FRONTEND_ORIGIN, OPTIONS
from scripts.verify_model2_postgres_fixture import pending

KEYS = (SPOT, VIX, *(row[0] for row in OPTIONS))


def synthetic_spot(tick):
    return 25000 + 12 * math.sin(tick / 7)


def chart_warmup(at):
    """Chart-only synthetic history preceding the first streamed quote."""
    end = int(at.timestamp()) // 5 * 5
    bars = []
    for offset in range(-300, 0, 5):
        samples = [synthetic_spot(offset + second) for second in range(5)]
        bars.append(
            dict(
                time=end + offset,
                open=samples[0],
                high=max(samples),
                low=min(samples),
                close=samples[-1],
            )
        )
    return bars


def quote_packet(at, closing=False, tick=0):
    message = pb.FeedResponse(type=pb.live_feed, currentTs=int(at.timestamp() * 1000))
    for key, value in ((SPOT, synthetic_spot(tick)), (VIX, 16)):
        data = message.feeds[key].fullFeed.indexFF
        data.ltpc.ltp = value
        data.ltpc.ltt = message.currentTs
    # Small deterministic variation makes the stream visibly change without altering strike selection.
    for i, (key, _, _) in enumerate(OPTIONS):
        bid, ask = (
            ((7, 8) if i % 2 == 0 else (3, 4)) if closing else ((15, 16) if i % 2 == 0 else (4, 5))
        )
        delta = (tick % 3) * 0.05
        data = message.feeds[key].fullFeed.marketFF
        data.ltpc.ltp = (bid + ask) / 2 + delta
        data.ltpc.ltt = message.currentTs
        level = data.marketLevel.bidAskQuote.add()
        level.bidP, level.askP, level.bidQ, level.askQ = bid + delta, ask + delta, 65, 65
    return message.SerializeToString()


def on_simulator_clock(event, now):
    """Command barriers originate on wall time; every simulated input shares exchange time."""
    return replace(event, observed_at=now)


class Simulation:
    def __init__(self, app, factory, settings):
        self.app, self.factory, self.settings = app, factory, settings
        self.state = {
            "stage": "IDLE",
            "message": "Start the synthetic upstream, then start the created paper session below.",
            "running": False,
            "connected": False,
            "ticks": 0,
            "quotes": [],
            "candles": [],
        }
        self.action = None
        self.guard = threading.Lock()
        self.stop = threading.Event()

    def control(self, action):
        with self.guard:
            if action == "start":
                if self.state["running"]:
                    raise ValueError("Simulation already running")
                self.state.update(
                    running=True,
                    stage="STARTING",
                    message="Starting a loopback WebSocket upstream...",
                )
                self.stop.clear()
                threading.Thread(target=self.run, daemon=True).start()
            elif action in {"disconnect", "reconnect", "target", "stop"}:
                if not self.state["running"]:
                    raise ValueError("Start the simulator first")
                if action == "target" and self.state.get("position") != "OPEN":
                    raise ValueError("Wait for an open position first")
                self.action = action
            else:
                raise ValueError("Unknown simulator action")
        return dict(self.state)

    def run(self):
        try:
            asyncio.run(self.loop())
        except Exception as exc:
            self.state.update(stage="FAILED", message=f"{type(exc).__name__}: {exc}")
        finally:
            self.state.update(running=False, connected=False)

    async def loop(self):
        from websockets.asyncio.server import serve

        owner = PostgresOwnership(self.factory)
        lease = owner.start(
            decoder_digest=DECODER_DIGEST, config_hash=DECODER_DIGEST, metadata_hash=DECODER_DIGEST
        )
        runtime = Model2Runtime(self.factory, lease)
        journal = PostgresInputStore(
            self.factory,
            owner=lease.owner,
            fence=lease.fence,
            stream=lease.stream,
            epoch=lease.epoch,
        )
        now = ENTRY_AT - timedelta(seconds=10)
        self.state.update(candles=chart_warmup(now), ticks=0, position=None, clock=now.isoformat())
        generation = 1
        connected = True
        closing = False
        entry_sent = False
        target_sent = False
        jump_ticks = 0

        def inject(*events):
            for event in journal.append(
                tuple(replace(e, quality=(), connection_generation=generation) for e in events)
            ):
                runtime.evaluate(event)

        async def upstream(socket):
            subscription = json.loads(await socket.recv())
            if set(subscription.get("data", {}).get("instrumentKeys", [])) != set(KEYS):
                await socket.close()
                return
            while not self.stop.is_set():
                if not connected:
                    await socket.close()
                    return
                await socket.send(quote_packet(now, closing, self.state["ticks"]))
                await asyncio.sleep(1)

        stream = None
        try:
            async with serve(upstream, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]

                class LocalMarket:
                    async def authorize_feed(self):
                        return SecretStr(f"ws://127.0.0.1:{port}")

                def connection():
                    return packets(
                        LocalMarket(),
                        KEYS,
                        instrument_limit=32,
                        open_timeout=5,
                        read_timeout=5,
                        max_packet_bytes=1048576,
                    )

                market = []
                for key, role in ((SPOT, "spot"), (VIX, "vix")):
                    market.append(
                        DatedInstrument(
                            InstrumentRequirement(key, key, "NSE", "INDEX", role),
                            ENTRY_AT.date(),
                            ENTRY_AT,
                            "NSE_INDEX",
                            None,
                            None,
                            canonical_json({"instrument_key": key}),
                        )
                    )
                for key, strike, option in OPTIONS:
                    market.append(
                        DatedInstrument(
                            InstrumentRequirement(
                                key,
                                key,
                                "NSE",
                                option,
                                "option",
                                (ENTRY_AT + timedelta(days=1)).date(),
                                SPOT,
                                Decimal(".01"),
                            ),
                            ENTRY_AT.date(),
                            ENTRY_AT,
                            "NSE_FO",
                            65,
                            Decimal(".05"),
                            canonical_json(
                                {
                                    "instrument_key": key,
                                    "strike_price": strike,
                                    "underlying_key": SPOT,
                                }
                            ),
                        )
                    )
                with self.factory.begin() as session:
                    body = persist_setup(
                        session,
                        tuple(market),
                        {
                            "entry_session": ENTRY_AT.date().isoformat(),
                            "expiry": (ENTRY_AT + timedelta(days=1)).date().isoformat(),
                            "schedule_reference": "SYNTHETIC CONTINUOUS SIMULATOR — NOT NSE",
                            "model2_provisional": True,
                        },
                    )
                # Use the real authenticated create API. Start/resume are submitted by the frontend.
                with TestClient(self.app, headers={"Origin": FRONTEND_ORIGIN}) as client:
                    client.post(
                        "/api/v1/auth/session",
                        json={"access_key": self.settings.stockbot_local_access_key},
                    ).raise_for_status()
                    result = client.post(
                        "/api/v1/live-trials",
                        json=body.model_dump(mode="json"),
                        headers={"Idempotency-Key": str(uuid4())},
                    )
                    result.raise_for_status()
                    trial_id = result.json()["id"]
                    self.state.update(
                        session_id=trial_id,
                        stage="STREAMING",
                        connected=True,
                        message="Synthetic quotes stream every second. Click Start session below.",
                        upstream=f"ws://127.0.0.1:{port}",
                    )
                    stream = connection()
                    while not self.stop.is_set():
                        if not owner.renew(lease):
                            raise RuntimeError("Simulator lost runtime ownership")
                        with self.guard:
                            action, self.action = self.action, None
                        if action == "stop":
                            break
                        if action == "disconnect" and connected:
                            connected = False
                            await stream.aclose()
                            stream = None
                            inject(pending(now, InputKind.GAP, {"cause": "SYNTHETIC_DISCONNECT"}))
                            self.state.update(
                                connected=False,
                                stage="DISCONNECTED",
                                message="Synthetic upstream disconnected. Reconnect, then explicitly resume below.",
                            )
                        if action == "reconnect" and not connected:
                            generation += 1
                            connected = True
                            stream = connection()
                            self.state.update(
                                connected=True,
                                stage="STREAMING",
                                message="Fresh synthetic quotes are arriving. Resume the paper session below.",
                            )
                        if action == "target":
                            closing = True
                            now = (ENTRY_AT + timedelta(days=1)).replace(
                                hour=3, minute=46, second=0
                            )
                            jump_ticks = 1
                            self.state.update(
                                message="Accelerated to expiry morning. Prices are moving toward the target."
                            )
                        target = runtime.subscription()
                        # Freeze the entry clock until the user starts, but process commands continuously.
                        for _ in range(4):
                            due = runtime.due(now=now)
                            if not due:
                                break
                            inject(*(on_simulator_clock(event, now) for event in due))
                            target = runtime.subscription()
                        if target and not entry_sent and now >= ENTRY_AT:
                            inject(
                                *(
                                    pending(
                                        ENTRY_AT,
                                        InputKind.BAR_FINAL,
                                        {
                                            "start": (ENTRY_AT - timedelta(minutes=5)).isoformat(),
                                            "end": ENTRY_AT.isoformat(),
                                            "close": value,
                                            "fidelity": "PROVIDER_COMPLETE",
                                        },
                                        origin=InputOrigin.REST_HISTORY,
                                        key=key,
                                        source_at=ENTRY_AT,
                                    )
                                    for key, value in ((SPOT, "25000"), (VIX, "16"))
                                )
                            )
                            entry_sent = True
                        if connected:
                            packet = await anext(stream)
                            # Journal receipt timestamps follow the synthetic clock in this isolated test database.
                            packet = replace(
                                packet, received_at=now, ingress_monotonic_ns=monotonic_ns()
                            )
                            batch = normalize_packet(
                                packet,
                                allowed_keys=frozenset(KEYS),
                                max_packet_bytes=1048576,
                                connection_generation=generation,
                            )
                            inject(*batch)
                            inject(
                                pending(
                                    now,
                                    InputKind.MARKET_STATUS,
                                    {"segment_status": {"NSE_FO": "NORMAL_OPEN"}},
                                    origin=InputOrigin.WS_UPDATE,
                                )
                            )
                            spot_row = next(row for row in batch if row.instrument_key == SPOT)
                            spot_price = float(
                                json.loads(spot_row.payload_json)["fields"]["last_price"]
                            )
                            bucket = int(now.timestamp()) // 5 * 5
                            candles = [dict(c) for c in self.state["candles"]]
                            if candles and candles[-1]["time"] == bucket:
                                candle = candles[-1]
                                candle.update(
                                    high=max(candle["high"], spot_price),
                                    low=min(candle["low"], spot_price),
                                    close=spot_price,
                                )
                            else:
                                candles.append(
                                    dict(
                                        time=bucket,
                                        open=spot_price,
                                        high=spot_price,
                                        low=spot_price,
                                        close=spot_price,
                                    )
                                )
                            self.state["candles"] = candles[-120:]
                            self.state["ticks"] += 1
                            self.state["last_packet_at"] = datetime.now(UTC).isoformat()
                            self.state["quotes"] = [
                                {
                                    "key": row.instrument_key,
                                    **json.loads(row.payload_json)["fields"],
                                }
                                for row in batch
                                if row.instrument_key not in (SPOT, VIX)
                            ]
                        else:
                            await asyncio.sleep(1)
                        if jump_ticks:
                            jump_ticks += 1
                            if jump_ticks >= 5 and not target_sent:
                                now = (ENTRY_AT + timedelta(days=1)).replace(
                                    hour=3, minute=55, second=0
                                )
                                inject(
                                    *(
                                        pending(
                                            now,
                                            InputKind.BAR_FINAL,
                                            {
                                                "close": "8" if i % 2 == 0 else "4",
                                                "volume": 100,
                                                "fidelity": "PROVIDER_COMPLETE",
                                            },
                                            origin=InputOrigin.REST_HISTORY,
                                            key=key,
                                            source_at=now,
                                        )
                                        for i, (key, _, _) in enumerate(OPTIONS)
                                    ),
                                    pending(
                                        now,
                                        InputKind.TIMER,
                                        {"trial_id": trial_id, "purpose": "MONITOR_COMPLETE"},
                                        source_at=now,
                                    ),
                                )
                                target_sent = True
                        positions = (
                            client.get(f"/api/v1/live-trials/{trial_id}/positions")
                            .json()
                            .get("items", [])
                        )
                        self.state["position"] = positions[0]["status"] if positions else None
                        self.state["clock"] = now.isoformat()
                        if target:
                            now += timedelta(seconds=1)
                self.state.update(
                    stage="STOPPED",
                    message="Simulator stopped. Saved test sessions remain in this test database.",
                )
        finally:
            if stream:
                await stream.aclose()
            owner.finish(lease, "CONTINUOUS_SIMULATION_ENDED", None)
