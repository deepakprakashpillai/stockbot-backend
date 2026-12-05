"""Run authenticated Model 2 paper journeys against disposable migrated PostgreSQL."""

import os
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.application.live.ingestion import PendingInput
from app.application.live.model2_admission import SPOT, VIX
from app.application.live.ownership import RuntimeLease
from app.cli.prepare_model2_paper import persist_setup
from app.core.config import get_settings
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.metadata import InstrumentRequirement
from app.domain.live.values import canonical_json
from app.infrastructure.live.input_store import PostgresInputStore
from app.infrastructure.live.model2_runtime import DECODER_DIGEST, Model2Runtime
from app.infrastructure.live.ownership_store import PostgresOwnership
from app.infrastructure.live.upstox.metadata import DatedInstrument
from app.main import create_app
from scripts.verify_model2_postgres_fixture import ENTRY_AT, pending
from tests.test_security_observability import FakeAuthStore, FakeRateLimiter

API = "/api/v1"
FRONTEND_ORIGIN = "http://localhost:5173"
OPTIONS = (
    ("NSE_FO|101", 25250, "CE"),
    ("NSE_FO|102", 25450, "CE"),
    ("NSE_FO|103", 24750, "PE"),
    ("NSE_FO|104", 24550, "PE"),
)


def exercise(
    client: TestClient,
    factory: sessionmaker[Session],
    lease: RuntimeLease,
    entry: datetime,
    *,
    interrupted: bool,
) -> None:
    expiry = entry + timedelta(days=1)
    market = [
        DatedInstrument(
            InstrumentRequirement(key, key, "NSE", "INDEX", role),
            entry.date(),
            entry,
            "NSE_INDEX",
            None,
            None,
            canonical_json({"instrument_key": key}),
        )
        for key, role in ((SPOT, "spot"), (VIX, "vix"))
    ]
    for key, strike, option in OPTIONS:
        market.append(
            DatedInstrument(
                InstrumentRequirement(
                    key, key, "NSE", option, "option", expiry.date(), SPOT, Decimal(".01")
                ),
                entry.date(),
                entry,
                "NSE_FO",
                65,
                Decimal(".05"),
                canonical_json(
                    {"instrument_key": key, "strike_price": strike, "underlying_key": SPOT}
                ),
            )
        )
    with factory.begin() as session:
        body = persist_setup(
            session,
            tuple(market),
            {
                "entry_session": entry.date().isoformat(),
                "expiry": expiry.date().isoformat(),
                "schedule_reference": "controlled HTTP lifecycle test",
                "model2_provisional": True,
            },
        )

    payload = body.model_dump(mode="json")
    check = client.post(f"{API}/live-trials/preflight", json=payload)
    assert check.status_code == 200 and check.json()["ready"], check.text
    identity = {"Idempotency-Key": str(uuid4())}
    response = client.post(f"{API}/live-trials", json=payload, headers=identity)
    assert response.status_code == 201, response.text
    created = response.json()
    assert client.post(f"{API}/live-trials", json=payload, headers=identity).json() == created
    trial_id = UUID(created["id"])
    address = f"{API}/live-trials/{trial_id}"
    runtime = Model2Runtime(factory, lease)
    journal = PostgresInputStore(
        factory, owner=lease.owner, fence=lease.fence, stream=lease.stream, epoch=lease.epoch
    )

    def inject(*batch: PendingInput, generation: int = 1) -> None:
        assert PostgresOwnership(factory).renew(lease), "Controlled runtime lost the lease"
        for row in journal.append(
            tuple(replace(item, quality=(), connection_generation=generation) for item in batch)
        ):
            runtime.evaluate(row)

    def operator(action: str, at: datetime, gaps: list[str] | None = None) -> dict:
        live = client.get(address).json()
        request = client.post(
            f"{address}/commands",
            json={
                "command": action,
                "expected_revision": live["revision"],
                "acknowledged_gap_ids": gaps or [],
            },
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert request.status_code == 202, request.text
        receipt = request.json()
        (cut,) = runtime.due(now=at)
        inject(replace(cut, observed_at=at))
        return client.get(f"{API}/live-trial-commands/{receipt['id']}").json()

    start = operator("START", entry - timedelta(seconds=5))
    assert start["status"] == "APPLIED", start
    assert runtime.subscription() is not None
    assert client.get(address).json()["state"] == "RUNNING"

    def books(at: datetime, *, closing: bool, generation: int) -> None:
        quotes = []
        for index, (key, _strike, _kind) in enumerate(OPTIONS):
            bid, ask = (
                (("7", "8") if index % 2 == 0 else ("3", "4"))
                if closing
                else (("15", "16") if index % 2 == 0 else ("4", "5"))
            )
            quotes.append(
                pending(
                    at,
                    InputKind.QUOTE_PATCH,
                    {
                        "fields": {
                            "bid_price": bid,
                            "ask_price": ask,
                            "bid_units": 65,
                            "ask_units": 65,
                        }
                    },
                    origin=InputOrigin.WS_UPDATE,
                    key=key,
                )
            )
        inject(
            pending(
                at,
                InputKind.MARKET_STATUS,
                {"segment_status": {"NSE_FO": "NORMAL_OPEN"}},
                origin=InputOrigin.WS_UPDATE,
            ),
            *quotes,
            generation=generation,
        )

    def quiet_tick(at: datetime, generation: int) -> None:
        inject(
            pending(
                at,
                InputKind.QUOTE_PATCH,
                {"fields": {"last_price": "25000"}},
                origin=InputOrigin.WS_UPDATE,
                key=SPOT,
            ),
            generation=generation,
        )

    def activate(at: datetime, generation: int) -> None:
        events = runtime.due(now=at)
        assert len(events) == 1 and events[0].kind == InputKind.INTENT_ACTIVATION, events
        inject(*events, generation=generation)

    inject(
        *(
            pending(
                entry,
                InputKind.BAR_FINAL,
                {
                    "start": (entry - timedelta(minutes=5)).isoformat(),
                    "end": entry.isoformat(),
                    "close": value,
                    "fidelity": "PROVIDER_COMPLETE",
                },
                origin=InputOrigin.REST_HISTORY,
                key=key,
                source_at=entry,
            )
            for key, value in ((SPOT, "25000"), (VIX, "16"))
        )
    )
    activate(entry, 1)
    books(entry, closing=False, generation=1)
    quiet_tick(entry + timedelta(seconds=1), 1)
    assert client.get(f"{address}/positions").json()["items"][0]["status"] == "OPEN"
    assert client.get(address).json()["latest_decision"]["type"] == "PAPER_OPENED"

    close_at = expiry.replace(hour=3, minute=55)  # 09:25 IST, after the opening check.
    if interrupted:
        inject(pending(entry + timedelta(seconds=5), InputKind.GAP, {"cause": "CONTROLLED_GAP"}))
        paused = client.get(address).json()
        assert paused["state"] == "PAUSED" and paused["gaps"], paused
        gap_ids = [gap["id"] for gap in paused["gaps"] if not gap["acknowledged"]]
        refused = operator("RESUME", close_at, gap_ids)
        assert refused["result"]["reason"] == "AWAITING_FRESH_PROVIDER_UPDATE", refused
        books(close_at, closing=True, generation=2)
        resumed = operator("RESUME", close_at + timedelta(milliseconds=100), gap_ids)
        assert resumed["status"] == "APPLIED", resumed
        quiet_tick(close_at + timedelta(milliseconds=200), 2)
        activate(close_at + timedelta(milliseconds=200), 2)
        generation = 2
    else:
        # Exercise the expiry morning opening and a completed-candle target trigger.
        books(close_at - timedelta(minutes=9), closing=True, generation=2)
        inputs = [
            pending(
                close_at,
                InputKind.BAR_FINAL,
                {
                    "close": "8" if index % 2 == 0 else "4",
                    "volume": 100,
                    "fidelity": "PROVIDER_COMPLETE",
                },
                origin=InputOrigin.REST_HISTORY,
                key=key,
                source_at=close_at,
            )
            for index, (key, _strike, _kind) in enumerate(OPTIONS)
        ]
        inject(
            *inputs,
            pending(
                close_at,
                InputKind.TIMER,
                {
                    "trial_id": str(trial_id),
                    "purpose": "MONITOR_COMPLETE",
                },
                source_at=close_at,
            ),
            generation=2,
        )
        activate(close_at, 2)
        generation = 2

    books(close_at + timedelta(seconds=1), closing=True, generation=generation)
    quiet_tick(close_at + timedelta(seconds=2), generation)
    position = client.get(f"{address}/positions").json()["items"][0]
    assert position["status"] == "CLOSED", position
    assert Decimal(position["realized_net"]) == Decimal(250), position
    result = client.get(f"{address}/report").json()
    assert result["fixture_only"] is False and result["counted_trial"] is False
    assert Decimal(result["paper"]["realized_net"]) == Decimal(250), result
    latest = client.get(address).json()["latest_decision"]
    assert latest["type"] == "PAPER_CLOSED"
    assert latest["reasons"] == ["FEED_RECOVERY" if interrupted else "TARGET"], latest
    assert operator("STOP", close_at + timedelta(seconds=3))["status"] == "APPLIED"


def main() -> None:
    url = os.environ["STOCKBOT_TEST_DATABASE_URL"]
    if os.environ.get("STOCKBOT_ENV") != "test" or make_url(url).host not in {
        "127.0.0.1",
        "localhost",
    }:
        raise ValueError("Run only against the migrated test database on loopback")
    os.environ["MODEL2_ENABLED"] = "true"
    get_settings.cache_clear()
    settings = get_settings().model_copy(
        update={
            "live_data_enabled": True,
            "live_trials_enabled": True,
            "live_paper_enabled": True,
            "authentication_required": True,
            "cors_origins": [FRONTEND_ORIGIN],
        }
    )
    engine = create_engine(url)
    try:
        factory = sessionmaker(engine, autoflush=False, expire_on_commit=False)
        app = create_app(settings=settings)
        app.state.session_factory = factory
        app.state.realtime_ticket_store = FakeAuthStore()
        app.state.rate_limiter = FakeRateLimiter()
        owner = PostgresOwnership(factory)
        with TestClient(app, headers={"Origin": FRONTEND_ORIGIN}) as client:
            assert client.get(f"{API}/live-trials").status_code == 401
            login = client.post(
                f"{API}/auth/session", json={"access_key": settings.stockbot_local_access_key}
            )
            assert login.status_code == 200, login.text
            for offset in (0, 7):
                lease = owner.start(
                    decoder_digest=DECODER_DIGEST,
                    config_hash=DECODER_DIGEST,
                    metadata_hash=DECODER_DIGEST,
                )
                try:
                    exercise(
                        client,
                        factory,
                        lease,
                        ENTRY_AT + timedelta(days=offset),
                        interrupted=bool(offset),
                    )
                finally:
                    owner.finish(lease, "MODEL2_HTTP_LIFECYCLE_FINISHED", None)
        print("MODEL2_AUTHENTICATED_HTTP_LIFECYCLE_PASSED")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
