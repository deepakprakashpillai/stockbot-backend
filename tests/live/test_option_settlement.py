import hashlib
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.application.live.option_execution_checkpoint import OptionExecutionCheckpoint
from app.domain.live.events import InputKind
from app.domain.live.option_execution import OptionAccount
from app.domain.live.option_recovery import OptionRecovery
from app.domain.live.option_settlement import (
    ReviewedSettlementMapping,
    SettlementEvidence,
    read_official_csv,
    settle_basket,
    settlement_times,
)
from app.domain.live.option_strategy import OptionIndex
from app.domain.model2.market import EXCHANGE_ZONE
from tests.live.test_option_execution import attempt, event, filled
from tests.live.test_option_market_inputs import calendar_for

CLOSE = datetime(2026, 12, 1, 15, 30, tzinfo=EXCHANGE_ZONE)


def evidence(price="25000", **updates):
    values = dict(
        index=OptionIndex.NIFTY,
        expiry=CLOSE.date(),
        price=price,
        source_url="https://nsearchives.nseindia.com/fixture.csv",
        source_reference="FIXTURE_ONLY_official-close.csv",
        source_sha256="a" * 64,
        source_field="Closing Index Value",
        notice_reference="FIXTURE_ONLY_NOTICE",
        notice_sha256="b" * 64,
        verified_by="fixture-operator",
        verified_at=CLOSE + timedelta(minutes=30),
        published_at=CLOSE + timedelta(minutes=20),
        available_at=CLOSE + timedelta(minutes=30),
        method="VERIFIED_SOURCE",
        fixture_only=True,
    )
    return SettlementEvidence(**(values | updates))


@pytest.mark.parametrize("legs,hedge", [(2, False), (2, True), (4, False)])
@pytest.mark.parametrize(
    "spot", ["0.01", "24500", "24750", "25000", "25500", "25600", "25700", "30000"]
)
def test_intrinsic_settlement_and_round_trip_fees_survive_restart(legs, hedge, spot):
    pending = attempt(legs, hedge=hedge)
    entry = filled(pending)
    account = OptionAccount().apply(entry)
    proof = evidence(spot)
    result = settle_basket(
        entry.request.basket,
        entry.request.position_id,
        entry.cash_flow,
        proof,
        index=OptionIndex.NIFTY,
        at=proof.available_at,
        closes_at=CLOSE,
        fixture_only=True,
    )
    expected = tuple(
        max(
            Decimal(0),
            Decimal(spot) - leg.strike if leg.option_type == "CE" else leg.strike - Decimal(spot),
        )
        * leg.lot_size
        * (1 if leg.side == "BUY" else -1)
        for leg in entry.request.basket.legs
    )
    assert result.leg_cash_flows == expected
    assert result.net_pnl == entry.cash_flow + sum(expected) - 100 * legs
    closed = account.settle(result)
    assert closed.entry is None and not closed.trades and len(closed.settlements) == 1
    state = OptionExecutionCheckpoint(
        closed, None, outcome="OFFICIAL_SETTLED", signal_complete=True
    )
    cuts = {cut.sequence: cut for cut in (entry.initial.cut, entry.final.cut)}
    restored = OptionExecutionCheckpoint.restore(state.snapshot(), cuts.__getitem__, cursor=100)
    assert restored == state
    with pytest.raises(ValueError, match="duplicate"):
        restored.account.settle(result)


@pytest.mark.parametrize(
    "changes",
    [
        {"index": OptionIndex.SENSEX, "source_url": "https://www.bseindia.com/fixture.csv"},
        {"expiry": CLOSE.date() + timedelta(days=1)},
        {"fixture_only": False},
        {"published_at": CLOSE - timedelta(seconds=1)},
        {"available_at": CLOSE + timedelta(hours=1), "verified_at": CLOSE + timedelta(hours=1)},
    ],
)
def test_foreign_premature_or_future_evidence_cannot_settle(changes):
    entry = filled(attempt())
    with pytest.raises(ValueError):
        settle_basket(
            entry.request.basket,
            entry.request.position_id,
            entry.cash_flow,
            evidence(**changes),
            index=OptionIndex.NIFTY,
            at=CLOSE + timedelta(minutes=30),
            closes_at=CLOSE,
            fixture_only=True,
        )


@pytest.mark.parametrize(
    "updates",
    [
        {"price": "NaN"},
        {"price": "0"},
        {"source_url": "https://nseindia.com.evil.example/close"},
        {"source_url": "http://www.nseindia.com/close"},
        {"source_url": "https://www.bseindia.com/close"},
        {"available_at": CLOSE.replace(tzinfo=None)},
    ],
)
def test_invalid_official_source_records_are_rejected(updates):
    with pytest.raises(ValueError):
        evidence(**updates)


def test_reviewed_csv_requires_exact_index_expiry_file_and_independent_price():
    raw = b"Index Name,Index Date,Closing Index Value\nNIFTY 50,01-12-2026,25000\nNIFTY BANK,01-12-2026,55000\n"
    mapping = ReviewedSettlementMapping(
        index=OptionIndex.NIFTY,
        expiry=CLOSE.date(),
        index_field="Index Name",
        index_value="NIFTY 50",
        date_field="Index Date",
        date_format="%d-%m-%Y",
        price_field="Closing Index Value",
        value_kind="OFFICIAL_UNDERLYING_INDEX_CLOSE",
        raw_sha256=hashlib.sha256(raw).hexdigest(),
        notice_sha256="b" * 64,
        notice_reference="FIXTURE",
        notice_price=25000,
        verified_by="fixture-operator",
    )
    assert read_official_csv(raw, mapping) == 25000
    for changed in (
        mapping.model_copy(update={"notice_price": Decimal(15)}),
        mapping.model_copy(update={"expiry": CLOSE.date() + timedelta(days=1)}),
    ):
        with pytest.raises(ValueError):
            read_official_csv(raw, changed)
    with pytest.raises(ValueError):
        read_official_csv(raw + raw.splitlines(keepends=True)[1], mapping)
    with pytest.raises(ValueError):
        read_official_csv(b"SETTLE_PR\n15\n", mapping)


def test_unresolved_deadline_uses_next_sourced_trading_session():
    calendar = calendar_for()
    close, deadline = settlement_times(calendar, CLOSE.date())
    assert close == CLOSE
    assert deadline == datetime(2026, 12, 2, 10, tzinfo=EXCHANGE_ZONE)


def test_continuous_thirty_seconds_and_another_gap_are_checkpointed():
    recovery = OptionRecovery().advance(event(10, 0, InputKind.GAP), healthy=False)
    for second in range(1, 31):
        recovery = recovery.advance(event(10 + second, second), healthy=True)
        assert recovery.blocked
    recovery = recovery.advance(event(41, 31), healthy=True)
    assert not recovery.blocked and recovery.gaps[0].end_sequence == 41
    recovery = recovery.advance(event(42, 32, InputKind.GAP), healthy=False)
    assert recovery.blocked and len(recovery.gaps) == 2
    state = OptionExecutionCheckpoint(OptionAccount(), None, recovery=recovery)
    assert OptionExecutionCheckpoint.restore(state.snapshot(), lambda _: None, cursor=100) == state


def test_restart_timer_adopts_first_socket_generation_then_detects_another_reconnect():
    state = OptionRecovery().interrupt(event(1, 0, generation=0), "RESTART")
    state = state.advance(event(2, 1, generation=2), healthy=True)
    assert state.generation == 2
    for second in range(2, 32):
        state = state.advance(event(second + 1, second, generation=2), healthy=True)
    assert not state.blocked
    state = state.advance(event(34, 32, generation=3), healthy=True)
    assert state.blocked and state.generation == 3 and len(state.gaps) == 2


@pytest.mark.parametrize("interruption", ["silence", "unhealthy", "connection", "gap"])
def test_health_countdown_resets_after_any_interruption(interruption):
    state = OptionRecovery().interrupt(event(1, 0), "FIXTURE")
    for second in range(1, 20):
        state = state.advance(event(second + 1, second), healthy=True)
    cut = event(22, 20)
    healthy = True
    if interruption == "silence":
        cut = event(22, 25)
    elif interruption == "unhealthy":
        healthy = False
    elif interruption == "connection":
        cut = replace(cut, connection_generation=2)
    else:
        cut = replace(cut, kind=InputKind.GAP)
    state = state.advance(cut, healthy=healthy)
    assert state.blocked and state.healthy_since != event(2, 1).available_at
    assert state.gaps[0].ended_at is None
