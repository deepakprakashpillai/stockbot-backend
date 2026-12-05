"""Focused offline checks for the new fixture controls and execution path."""

import signal
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from threading import Event
from uuid import UUID

from fastapi.testclient import TestClient

from app.application.live.recovery import resume_blocker
from app.domain.live.algorithm import IntentAction
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.paper import (
    Contract,
    FixturePaperPolicy,
    Intent,
    Leg,
    Side,
    account_fill,
    activation_from_event,
    match,
)
from app.domain.live.quotes import QuoteField, QuotePatch, QuoteView
from app.infrastructure.live.watchdog import supervise
from app.main import create_app

NOW = datetime(2026, 1, 1, tzinfo=UTC)
A, B = "FIXTURE|A", "FIXTURE|B"


def _event(sequence, kind, at, *, key=None, intent_id=None):
    return InputEnvelope(
        stream_id=UUID(int=1),
        runtime_epoch=UUID(int=2),
        sequence=sequence,
        kind=kind,
        origin=InputOrigin.SYSTEM if intent_id else InputOrigin.WS_UPDATE,
        instrument_key=key,
        received_at=at,
        available_at=at,
        source_at=None,
        ingress_monotonic_ns=sequence,
        connection_generation=1,
        content_hash="a" * 64,
        payload={"intent_id": str(intent_id)} if intent_id else {},
        quality=("FIXTURE_ONLY",),
        system_event_key=f"intent-activation:{intent_id}" if intent_id else None,
    )


def _book(key, sequence, at, bid, ask):
    return QuoteView(key).apply(
        QuotePatch(
            key,
            at,
            InputOrigin.WS_UPDATE,
            {
                QuoteField.BID_PRICE: Decimal(bid),
                QuoteField.ASK_PRICE: Decimal(ask),
                QuoteField.BID_UNITS: 20,
                QuoteField.ASK_UNITS: 20,
            },
        ),
        sequence,
    )


def test_fixture_basket_is_causal_and_reconciles_net_140():
    policy = FixturePaperPolicy(
        activation_delay_ms=0,
        max_quote_age_ms=1000,
        max_cross_leg_skew_ms=500,
        depth_participation=Decimal(1),
        adverse_slippage_bps=Decimal(0),
        intent_lifetime_ms=10000,
        basket_fee=Decimal(5),
        maximum_reserved_loss=Decimal(400),
    )
    position_id = UUID(int=3)
    contracts = {key: Contract(key, Decimal(1), 10, date(2026, 1, 2)) for key in (A, B)}
    entry = Intent(
        UUID(int=4),
        position_id,
        IntentAction.ENTRY,
        (Leg(A, Side.BUY, 10), Leg(B, Side.SELL, 10)),
        1,
        NOW + timedelta(seconds=10),
    )
    activation = activation_from_event(
        entry, _event(2, InputKind.INTENT_ACTIVATION, NOW, intent_id=entry.id), policy
    )
    late = NOW + timedelta(milliseconds=100)
    quote = _event(4, InputKind.QUOTE_PATCH, late, key=B)
    options = dict(session_date=NOW.date(), session_ready=True, used_depth={})
    books = {A: _book(A, 3, NOW - timedelta(milliseconds=1), 99, 100), B: _book(B, 4, late, 60, 61)}
    assert match(entry, activation, quote, books, contracts, policy, **options) == ()
    books[A] = _book(A, 3, late, 99, 100)
    fills = match(entry, activation, quote, books, contracts, policy, **options)
    assert [fill.price for fill in fills] == [Decimal(100), Decimal(60)]
    cash, held = account_fill(entry, fills, policy, Decimal(10000), None)
    assert cash == 9595
    exit_intent = Intent(
        UUID(int=5),
        position_id,
        IntentAction.EXIT,
        (Leg(A, Side.SELL, 10), Leg(B, Side.BUY, 10)),
        5,
        entry.expires_at,
    )
    close = activation_from_event(
        exit_intent, _event(6, InputKind.INTENT_ACTIVATION, late, intent_id=exit_intent.id), policy
    )
    last = late + timedelta(milliseconds=100)
    fills = match(
        exit_intent,
        close,
        _event(8, InputKind.QUOTE_PATCH, last, key=B),
        {A: _book(A, 7, last, 120, 121), B: _book(B, 8, last, 64, 65)},
        contracts,
        policy,
        **options,
    )
    cash, settled = account_fill(exit_intent, fills, policy, cash, held)
    assert (cash, settled.realized_gross, settled.realized_net) == (10140, 150, 140)


def test_live_routes_are_authenticated_and_explicit():
    app = create_app()
    schema = app.openapi()
    assert "/api/v1/live-trials/{trial_id}/ledger" in schema["paths"]
    assert "/api/v1/live-trials/{trial_id}/report" in schema["paths"]
    assert "/api/v1/market-data/status" in schema["paths"]
    client = TestClient(app)
    assert client.get("/api/v1/live-algorithms").status_code == 401
    assert client.get(f"/api/v1/live-trials/{UUID(int=1)}/report").status_code == 401


def test_watchdog_reaps_a_hung_worker_and_resume_stays_explicit():
    command = [
        sys.executable,
        "-c",
        "from app.infrastructure.live.watchdog import notify; "
        "import time; notify('heartbeat'); notify('reduce-start'); time.sleep(10)",
    ]
    code, cause = supervise(command, stop=Event(), hard_seconds=0.1)
    assert (code, cause) == (-signal.SIGKILL, "REDUCER_TIMEOUT")
    assert (
        resume_blocker([UUID(int=1)], [], has_open_position=False) == "GAP_ACKNOWLEDGEMENT_REQUIRED"
    )
    assert resume_blocker([], [], has_open_position=True) == "OPEN_POSITION_CONTINUATION_UNAPPROVED"
