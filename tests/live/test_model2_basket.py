from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import MagicMock
from uuid import UUID

import pytest

from app.application.live.model2_checkpoint import Model2Checkpoint
from app.application.live.model2_execution import ExitPlan, PaperAttempt
from app.application.live.model2_paper import Model2PaperAccount, paper_legs
from app.application.live.model2_signal_measurement import measure_signal_to_basket
from app.application.live.model2_signals import decide_exit, select_entry
from app.application.live.model2_timers import due_attempt_timer, due_session_timer
from app.application.live.ownership import RuntimeLease
from app.db.models.live import LiveTrialSession
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.model2_basket import BasketLeg, Model2Basket
from app.domain.live.quotes import QuoteField, QuotePatch, QuoteView
from app.domain.live.values import canonical_hash
from app.domain.model2.calendar import Model2Calendar, Model2Session, WeeklyCycle
from app.domain.model2.execution import ALGORITHM_CODE_VERSION, ALGORITHM_KEY
from app.domain.model2.market import Model2Contract, Provenance
from app.domain.model2.models import CondorSelection, LegRole, SelectedLeg, Side
from app.domain.model2.risk import RiskState
from app.infrastructure.live import model2_dispatch, model2_store

NOW = datetime(2026, 11, 23, 9, 50, tzinfo=UTC)
LEGS = tuple(
    BasketLeg(key, side, 65, Decimal("0.05"))
    for key, side in (
        ("short_call", Side.SELL),
        ("wing_call", Side.BUY),
        ("short_put", Side.SELL),
        ("wing_put", Side.BUY),
    )
)


def event(
    sequence: int,
    seconds: float,
    kind: InputKind = InputKind.TIMER,
    instrument: str | None = None,
) -> InputEnvelope:
    stamp = NOW + timedelta(seconds=seconds)
    return InputEnvelope(
        UUID(int=1),
        UUID(int=2),
        sequence,
        kind,
        instrument,
        None,
        stamp,
        stamp,
        sequence,
        1,
        InputOrigin.WS_UPDATE if kind == InputKind.QUOTE_PATCH else InputOrigin.SYSTEM,
        "a" * 64,
        {},
        (),
    )


def quote(
    key: str,
    sequence: int,
    seconds: float,
    bid: str,
    ask: str,
    units: int = 65,
    origin: InputOrigin = InputOrigin.WS_UPDATE,
) -> QuoteView:
    return QuoteView(key).apply(
        QuotePatch(
            key,
            NOW + timedelta(seconds=seconds),
            origin,
            {
                QuoteField.BID_PRICE: Decimal(bid),
                QuoteField.ASK_PRICE: Decimal(ask),
                QuoteField.BID_UNITS: units,
                QuoteField.ASK_UNITS: units,
            },
        ),
        sequence,
    )


def books() -> dict[str, QuoteView]:
    return {leg.key: quote(leg.key, index, -20, "10", "11") for index, leg in enumerate(LEGS, 1)}


def bar(sequence: int, key: str, close: str) -> InputEnvelope:
    return replace(
        event(sequence, 0, InputKind.BAR_FINAL, key),
        origin=InputOrigin.REST_HISTORY,
        source_at=NOW,
        payload={
            "start": (NOW - timedelta(minutes=5)).isoformat(),
            "end": NOW.isoformat(),
            "close": close,
            "fidelity": "PROVIDER_COMPLETE",
        },
    )


@pytest.mark.parametrize(
    ("spot_delay", "vix_delay", "decision_time", "available"),
    [
        (0, 0, 0, True),
        (0.000001, 0, 0, False),
        (0, 0.000001, 0, False),
        (0, 0.000001, 300, True),
        (0, 300.000001, 300, False),
    ],
)
def test_entry_only_uses_bars_available_at_the_decision_cut(
    spot_delay: float, vix_delay: float, decision_time: float, available: bool
) -> None:
    cycle = WeeklyCycle(NOW.date() + timedelta(days=1), NOW.date(), "READY")

    def arriving(sequence: int, key: str, close: str, delay: float) -> InputEnvelope:
        received = NOW + timedelta(seconds=delay)
        return replace(bar(sequence, key, close), received_at=received, available_at=received)

    contracts = MagicMock()
    contracts.contract.return_value = None
    signal = select_entry(
        cycle,
        event(4, decision_time),
        spot=arriving(1, "spot", "25000", spot_delay),
        vix=arriving(2, "vix", "16", vix_delay),
        spot_key="spot",
        vix_key="vix",
        contracts=contracts,
    )
    if available:
        assert signal.bar_sequences == (1, 2)
        assert contracts.contract.called
    else:
        assert signal.decision.reason == "WAITING_FOR_ENTRY_BARS"
        assert not signal.bar_sequences
        contracts.contract.assert_not_called()


@pytest.mark.parametrize("gap", [False, True])
def test_measurement_starts_at_signal_and_waits_for_all_four_books(gap: bool) -> None:
    status = replace(
        event(1, -1, InputKind.MARKET_STATUS),
        origin=InputOrigin.WS_UPDATE,
        payload={"segment_status": {"NSE_FO": "NORMAL_OPEN"}},
    )

    def book(sequence: int, seconds: float, key: str, ask_units: int = 65) -> InputEnvelope:
        return replace(
            event(sequence, seconds, InputKind.QUOTE_PATCH, key),
            payload={
                "fields": {
                    "bid_price": "10",
                    "ask_price": "11",
                    "bid_units": 65,
                    "ask_units": ask_units,
                }
            },
        )

    early = tuple(book(i, -0.5, leg.key) for i, leg in enumerate(LEGS[:3], 2))
    cycle = WeeklyCycle(NOW.date() + timedelta(days=1), NOW.date(), "READY")
    contracts = MagicMock()
    contracts.contract.side_effect = tuple(
        Model2Contract(
            leg.key,
            leg.key,
            cycle.expiry,
            strike,
            kind,
            leg.units,
            leg.tick,
            Provenance("synthetic", "a" * 64),
        )
        for leg, strike, kind in zip(
            LEGS, (25250, 25450, 24750, 24550), ("CE", "CE", "PE", "PE"), strict=True
        )
    )
    spot, vix = bar(5, "spot", "25000"), bar(6, "vix", "16")
    signal = select_entry(
        cycle, event(7, 0), spot=spot, vix=vix, spot_key="spot", vix_key="vix", contracts=contracts
    )
    assert signal.decision.selection is not None
    missing_depth = book(8, 0.2, LEGS[-1].key, ask_units=1)
    finish = book(10, 0.45, LEGS[-1].key)
    between = event(9, 0.3, InputKind.GAP) if gap else event(9, 0.3)
    measured = measure_signal_to_basket(
        signal.cut,
        paper_legs(signal.decision.selection, closing=False),
        (status, *early, spot, vix, signal.cut, missing_depth, between, finish),
        quote_age=timedelta(seconds=30),
        market_window=(NOW - timedelta(minutes=1), NOW + timedelta(minutes=2)),
        segment="NSE_FO",
        entry_deadline=NOW + timedelta(minutes=1),
    )
    assert measured.signal_sequence == 7
    assert measured.status == ("INTERRUPTED" if gap else "OBSERVED")
    assert measured.qualifying_sequence == (None if gap else 10)
    assert measured.elapsed == (None if gap else timedelta(milliseconds=450))


def test_worse_price_per_leg_and_separate_slippage_with_a_quiet_book() -> None:
    basket = Model2Basket(LEGS, event(5, 0, InputKind.INTENT_ACTIVATION), timedelta(seconds=30))
    feed = event(6, 0, InputKind.QUOTE_PATCH, "index")
    initial = basket.check(event(7, 0), books(), feed, session_ready=True)
    assert initial is not None
    changed = books() | {
        "short_call": quote("short_call", 8, 0.5, "9", "10"),
        "wing_call": quote("wing_call", 9, 0.8, "11", "12"),
        "short_put": quote("short_put", 10, 0.9, "11", "12"),
        "wing_put": quote("wing_put", 11, 0.9, "9", "10"),
    }
    early = basket.check(event(12, 0.99), changed, feed, session_ready=True)
    recheck = basket.check(event(13, 1), changed, feed, session_ready=True)
    assert early is not None and recheck is not None
    assert basket.price(initial, early) == ()
    fills = basket.price(initial, recheck)
    assert [fill.price for fill in fills] == list(map(Decimal, ["9", "12", "10", "11"]))
    assert [fill.comparison_price for fill in fills] == list(
        map(Decimal, ["8.80", "12.25", "9.80", "11.25"])
    )
    assert fills[0].initial.input_sequence == 1 and fills[0].recheck.input_sequence == 8


def test_unusable_sets_and_entry_deadline_prevent_a_fill() -> None:
    basket = Model2Basket(
        LEGS,
        event(5, 0, InputKind.INTENT_ACTIVATION),
        timedelta(seconds=30),
        NOW + timedelta(seconds=2),
    )
    feed = event(6, 0, InputKind.QUOTE_PATCH, "index")
    cut = event(8, 1)
    wing = "wing_put"
    baseline = books()
    for unusable in (
        {key: view for key, view in baseline.items() if key != wing},
        baseline | {wing: quote(wing, 7, 0, "10", "11", units=64)},
        baseline | {wing: quote(wing, 7, -30, "10", "11")},
        baseline | {wing: quote(wing, 7, 1.1, "10", "11")},
        baseline | {wing: quote(wing, 9, 1, "10", "11")},
        baseline | {wing: quote(wing, 7, 0, "12", "11")},
        baseline | {wing: quote(wing, 7, 0, "10", "11", origin=InputOrigin.WS_INITIAL_SNAPSHOT)},
    ):
        assert basket.check(cut, unusable, feed, session_ready=True) is None
    assert basket.check(cut, baseline, feed, session_ready=False) is None
    assert (
        basket.check(replace(cut, connection_generation=2), baseline, feed, session_ready=True)
        is None
    )
    assert basket.check(event(9, 2), baseline, feed, session_ready=True) is None
    assert (
        replace(basket, entry_deadline=None).check(
            event(9, 2.001), baseline, feed, session_ready=True
        )
        is None
    )


def test_qualified_model2_entry_and_exit_reconcile_and_block_overlapping_cycles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry_day = NOW.date()
    expiry = entry_day + timedelta(days=1)
    cycle = WeeklyCycle(expiry, entry_day, "READY")
    selection = CondorSelection(
        cycle,
        Decimal(25000),
        Decimal(16),
        200,
        tuple(
            SelectedLeg(
                role,
                Model2Contract(
                    leg.key,
                    leg.key,
                    expiry,
                    strike,
                    kind,
                    leg.units,
                    leg.tick,
                    Provenance("synthetic", "a" * 64),
                ),
            )
            for role, leg, strike, kind in zip(
                LegRole, LEGS, (25250, 25450, 24750, 24550), ("CE", "CE", "PE", "PE"), strict=True
            )
        ),
    )
    account, reason = Model2PaperAccount(RiskState(Decimal(500000))).start_cycle(cycle)
    assert reason is None

    class Lookup:
        def contract(self, expiry: date, strike: int, option_type: str) -> Model2Contract | None:
            return next(
                (
                    leg.contract
                    for leg in selection.legs
                    if (leg.contract.expiry, leg.contract.strike, leg.contract.option_type)
                    == (expiry, strike, option_type)
                ),
                None,
            )

    spot, vix = bar(1, "spot", "25000"), bar(2, "vix", "16")
    inputs = {"spot": spot, "vix": vix, "spot_key": "spot", "vix_key": "vix"}
    too_soon = select_entry(cycle, event(1, 0), contracts=Lookup(), **inputs)
    assert too_soon.decision.reason == "WAITING_FOR_ENTRY_BARS"
    signal = select_entry(cycle, event(4, 0), contracts=Lookup(), **inputs)
    assert signal.decision.selection == selection and signal.bar_sequences == (1, 2)
    entry_id = UUID(int=3)
    activation = replace(
        event(5, 0, InputKind.INTENT_ACTIVATION),
        payload={"intent_id": str(entry_id)},
        system_event_key=f"intent-activation:{entry_id}",
    )
    pending = PaperAttempt.entry(
        signal,
        activation,
        timedelta(seconds=30),
        NOW + timedelta(minutes=1),
    )
    entry = pending.basket
    entry_books = {
        leg.key: quote(leg.key, i, 0, *("15", "16") if leg.side == Side.SELL else ("4", "5"))
        for i, leg in enumerate(LEGS, 6)
    }
    feed = event(10, 0, InputKind.QUOTE_PATCH, "index")
    first = entry.check(event(11, 0), entry_books, feed, session_ready=True)
    early = entry.check(event(12, 0.5), entry_books, feed, session_ready=True)
    second = entry.check(event(13, 1), entry_books, feed, session_ready=True)
    assert first is not None and early is not None and second is not None
    with pytest.raises(ValueError, match="two qualifying basket checks"):
        account.enter(selection, first, early)
    lower_credit = entry_books | {
        "wing_call": quote("wing_call", 7, 0, "8", "9"),
        "wing_put": quote("wing_put", 9, 0, "8", "9"),
    }
    lower_first = entry.check(event(11, 0), lower_credit, feed, session_ready=True)
    lower_second = entry.check(event(13, 1), lower_credit, feed, session_ready=True)
    assert lower_first is not None and lower_second is not None
    assert account.enter(selection, lower_first, lower_second) == (account, "RISK_CAP")

    checking = pending.advance(account, first.cut, entry_books, feed, session_ready=True)
    assert checking.attempt is not None and checking.account.position is None
    timer_args = {"generation": 1, "monotonic_ns": 1}
    trial_id = UUID(int=10)
    session_day = Model2Session(entry_day, "NORMAL", time(9, 15), time(15, 30))
    signal_timer = due_session_timer(trial_id, cycle, session_day, now=NOW, **timer_args)
    assert signal_timer is not None and b'"purpose":"ENTRY"' in signal_timer.payload_json
    assert (
        due_session_timer(
            trial_id, cycle, session_day, now=NOW + timedelta(minutes=1), **timer_args
        )
        is None
    )
    assert due_attempt_timer(trial_id, checking.attempt, now=NOW, **timer_args) is None
    recheck_timer = due_attempt_timer(
        trial_id, checking.attempt, now=NOW + timedelta(seconds=1), **timer_args
    )
    assert recheck_timer is not None and b'"purpose":"RECHECK"' in recheck_timer.payload_json
    expired_timer = due_attempt_timer(
        trial_id, checking.attempt, now=NOW + timedelta(minutes=1), **timer_args
    )
    assert expired_timer is not None and b'"purpose":"ENTRY_EXPIRED"' in expired_timer.payload_json
    interrupted = checking.attempt.advance(
        account, event(12, 0.5, InputKind.GAP), entry_books, feed, session_ready=False
    )
    assert interrupted.attempt is None and interrupted.outcome == "INTENT_INTERRUPTED"
    lost_readiness = checking.attempt.advance(
        account, event(12, 0.5), entry_books, feed, session_ready=False
    )
    assert lost_readiness.attempt is not None and lost_readiness.attempt.initial is None
    lost_quote = checking.attempt.advance(
        account,
        event(12, 0.5),
        entry_books | {"wing_put": quote("wing_put", 12, 0.5, "4", "5", 0)},
        feed,
        session_ready=True,
    )
    assert lost_quote.attempt is not None and lost_quote.attempt.initial is None
    restarted = lost_quote.attempt.advance(
        account, second.cut, entry_books, feed, session_ready=True
    )
    assert restarted.attempt is not None and restarted.attempt.initial == second
    still_waiting = restarted.attempt.advance(
        account, event(14, 1.5), entry_books, feed, session_ready=True
    )
    assert still_waiting.attempt == restarted.attempt and still_waiting.outcome is None
    filled = restarted.attempt.advance(account, event(15, 2), entry_books, feed, session_ready=True)
    assert filled.outcome == "PAPER_OPENED"
    late_books = {
        leg.key: quote(leg.key, i, 59.5, *("15", "16") if leg.side == Side.SELL else ("4", "5"))
        for i, leg in enumerate(LEGS, 12)
    }
    late_feed = event(16, 59.5, InputKind.QUOTE_PATCH, "index")
    late_check = pending.advance(
        account, event(17, 59.5), late_books, late_feed, session_ready=True
    )
    assert late_check.attempt is not None and late_check.attempt.initial is not None
    expired_with_check = late_check.attempt.advance(
        account, event(18, 60), late_books, late_feed, session_ready=True
    )
    assert expired_with_check.attempt is None and expired_with_check.outcome == "SKIP_WINDOW"
    expired = pending.advance(account, event(12, 60), entry_books, feed, session_ready=True)
    assert expired.attempt is None and expired.outcome == "ENTRY_RETRY_PENDING"
    retry = replace(
        pending, basket=replace(pending.basket, entry_deadline=NOW + timedelta(minutes=6))
    )
    expired_retry = retry.advance(account, event(12, 360), entry_books, feed, session_ready=True)
    assert expired_retry.attempt is None and expired_retry.outcome == "SKIP_LEGS"
    opened = checking.attempt.advance(account, second.cut, entry_books, feed, session_ready=True)
    account = opened.account
    assert opened.outcome == "PAPER_OPENED" and account.position is not None
    assert account.position.entry.cash_flow() == Decimal(1300)
    assert account.position.budget.maximum_loss == Decimal(12100)
    assert account.start_cycle(cycle) == (account, "OPEN_POSITION_BLOCKS_ENTRY")

    # Verify the Postgres adapter stages both quote checks and all ledger rows
    # through one caller-owned session. No database connection is used here.
    trial = LiveTrialSession(
        id=UUID(int=10),
        mode="PAPER",
        paper_policy_id=UUID(int=11),
        algorithm_version_id=UUID(int=12),
        current_stream_id=activation.stream_id,
        starting_capital=Decimal(500000),
        revision=4,
        cursor=first.cut.sequence,
        definition={
            "algorithm": {"artifact_digest": "0" * 64},
            "policies": {"PAPER": {"fixture_only": False}},
        },
    )
    session = MagicMock()
    session.get.return_value.algorithm_key = ALGORITHM_KEY
    session.get.return_value.code_version = ALGORITHM_CODE_VERSION
    intent_row = session.execute.return_value.mappings.return_value
    intent_row.one_or_none.return_value = {
        "position_id": UUID(int=13),
        "source_sequence": signal.cut.sequence,
        "activation_sequence": activation.sequence,
        "expires_at": pending.basket.entry_deadline,
        "legs": [{"key": leg.key, "side": leg.side.value, "units": leg.units} for leg in LEGS],
    }
    session.execute.return_value.scalar_one_or_none.return_value = entry_id
    quote_events = [
        replace(
            event(view.sequence, 0, InputKind.QUOTE_PATCH, key),
            payload={"fields": {field.value: str(row.value) for field, row in view.fields.items()}},
        )
        for key, view in entry_books.items()
    ]
    session.scalars.return_value = [activation, first.cut, second.cut, *quote_events]
    monkeypatch.setattr(model2_store, "as_envelope", lambda value: value)
    write_checkpoint = MagicMock(return_value=trial)
    monkeypatch.setattr(model2_store, "commit_transition", write_checkpoint)
    lease = RuntimeLease(UUID(int=14), 1, activation.stream_id, activation.runtime_epoch)
    model2_store.commit_model2_fill(
        session, lease=lease, trial=trial, intent_id=entry_id, result=opened
    )
    transition = write_checkpoint.call_args.kwargs
    assert transition["new_cursor"] == second.cut.sequence
    saved_journal = {
        row.sequence: row for row in (activation, first.cut, second.cut, *quote_events)
    }
    pending_checkpoint = Model2Checkpoint(checking.account, checking.attempt)
    legacy_snapshot = pending_checkpoint.snapshot()
    legacy_snapshot["state"].pop("pending")
    assert (
        Model2Checkpoint.restore(
            legacy_snapshot, saved_journal.__getitem__, cursor=first.cut.sequence
        )
        == pending_checkpoint
    )
    assert Model2Checkpoint.restore(
        transition["checkpoint"], saved_journal.__getitem__, cursor=second.cut.sequence
    ) == Model2Checkpoint(account, None)
    trial.state = "RUNNING"
    trial.checkpoint_version = model2_store.CHECKPOINT_VERSION
    trial.checkpoint = pending_checkpoint.snapshot()
    trial.checkpoint_hash = canonical_hash(trial.checkpoint)
    factory = MagicMock()
    factory.begin.return_value.__enter__.return_value = session
    session.get.side_effect = lambda _model, key: trial if key == trial.id else saved_journal[key]
    session.scalar.return_value = None
    monkeypatch.setattr(model2_dispatch, "as_envelope", lambda value: value)
    advance = MagicMock()
    monkeypatch.setattr(model2_dispatch, "advance_model2_intent", advance)
    calendar = Model2Calendar(
        "fixture",
        entry_day,
        expiry,
        (session_day, Model2Session(expiry, "NORMAL", time(9, 15), time(15, 30))),
        (expiry,),
        Provenance("synthetic", "a" * 64),
        "fixture",
    )
    dispatch = model2_dispatch.Model2Dispatch(factory, lease, trial.id, calendar, "NSE_FO")
    timer_cut = replace(second.cut, payload={"trial_id": str(trial.id)})
    assert dispatch.evaluate(timer_cut)
    assert advance.call_args.kwargs["intent_id"] == entry_id
    assert advance.call_args.kwargs["cut"] == timer_cut
    session.scalar.return_value = UUID(int=22)  # An operator PAUSE or STOP is pending.
    assert not dispatch.evaluate(timer_cut)
    assert advance.call_count == 1
    session.get.side_effect = None
    with pytest.raises(LiveDomainError, match="invalid journal cut"):
        Model2Checkpoint.restore(
            transition["checkpoint"], saved_journal.__getitem__, cursor=first.cut.sequence
        )
    decision = transition["decisions"][0]
    assert decision.input_references["initial_cut"] == first.cut.sequence
    assert decision.outputs["fills"][0]["comparison_price"] == "14.70"
    writes = [(str(call.args[0]), call.args[1]) for call in session.execute.call_args_list]
    assert len([values for sql, values in writes if "INSERT INTO paper_fills" in sql]) == 4
    assert [values["delta"] for sql, values in writes if "UPDATE paper_accounts" in sql] == [
        Decimal(1300)
    ]
    session.commit.assert_not_called()
    session.scalars.return_value = [activation, first.cut, second.cut, *quote_events[:-1]]
    with pytest.raises(LiveDomainError, match="book evidence"):
        model2_store.commit_model2_fill(
            session,
            lease=lease,
            trial=trial,
            intent_id=entry_id,
            result=opened,
        )
    assert write_checkpoint.call_count == 1

    exit_seconds = 23 * 3600 + 10 * 60
    exit_legs = tuple(
        replace(leg, side=Side.BUY if leg.side == Side.SELL else Side.SELL) for leg in LEGS
    )
    exit_signal = event(14, exit_seconds)
    reason = decide_exit(account.position, exit_signal, liquidation_debit_points=Decimal(10))
    assert reason == "TIME"
    assert (
        decide_exit(
            account.position, exit_signal, liquidation_debit_points=Decimal(40), emergency=True
        )
        == "EMERGENCY"
    )
    planned = NOW + timedelta(seconds=exit_seconds)
    pending = PaperAttempt.exit(
        account,
        ExitPlan(planned, reason),
        replace(
            event(15, exit_seconds, InputKind.INTENT_ACTIVATION),
            payload={"intent_id": str(UUID(int=1))},
        ),
        timedelta(seconds=30),
    )
    alert_after = planned + timedelta(minutes=5)
    assert due_attempt_timer(trial_id, pending, now=alert_after, **timer_args) is None
    alert_timer = due_attempt_timer(
        trial_id, pending, now=alert_after + timedelta(microseconds=1), **timer_args
    )
    assert alert_timer is not None and b'"purpose":"EXIT_ALERT"' in alert_timer.payload_json
    assert (
        due_attempt_timer(
            trial_id,
            replace(pending, exit_alerted=True),
            now=alert_after + timedelta(seconds=1),
            **timer_args,
        )
        is None
    )
    monkeypatch.setattr(model2_store, "_require_model2_trial", lambda *_: "0" * 64)
    monkeypatch.setattr(model2_store, "_require_committed_cut", lambda *_: None)
    wait_session = MagicMock()
    wait_session.scalar.return_value = None
    trial.cursor = pending.basket.activation.sequence
    trial.checkpoint = Model2Checkpoint(account, pending).snapshot()
    trial.checkpoint_hash = canonical_hash(trial.checkpoint)
    saved_journal[pending.basket.activation.sequence] = pending.basket.activation
    wait_session.get.side_effect = lambda _model, key: saved_journal[key]
    alert_cut = event(16, exit_seconds + 300.000001)
    waiting = model2_store.advance_model2_intent(
        wait_session,
        lease=lease,
        trial=trial,
        intent_id=UUID(int=1),
        cut=alert_cut,
        market_window=None,
        segment="NSE_FO",
    )
    assert waiting.attempt is not None and waiting.attempt.exit_alerted
    assert waiting.account == account and waiting.outcome is None
    alert_transition = write_checkpoint.call_args.kwargs
    assert [item.decision_type for item in alert_transition["decisions"]] == [
        "PAPER_EXIT_DELAY_ALERT"
    ]
    trial.cursor = alert_cut.sequence
    trial.checkpoint = alert_transition["checkpoint"]
    trial.checkpoint_hash = canonical_hash(trial.checkpoint)
    still_open = model2_store.advance_model2_intent(
        wait_session,
        lease=lease,
        trial=trial,
        intent_id=UUID(int=1),
        cut=event(17, exit_seconds + 301),
        market_window=None,
        segment="NSE_FO",
    )
    assert still_open.attempt == waiting.attempt
    assert write_checkpoint.call_args.kwargs["decisions"] == []
    exit_books = {
        leg.key: quote(
            leg.key, i, exit_seconds, *("7", "8") if leg.side == Side.BUY else ("3", "4")
        )
        for i, leg in enumerate(exit_legs, 16)
    }
    feed = event(20, exit_seconds, InputKind.QUOTE_PATCH, "index")
    first = pending.basket.check(event(21, exit_seconds), exit_books, feed, session_ready=True)
    second = pending.basket.check(event(22, exit_seconds + 1), exit_books, feed, session_ready=True)
    assert first is not None and second is not None
    checking = pending.advance(account, first.cut, exit_books, feed, session_ready=True)
    assert checking.attempt is not None
    closed = checking.attempt.advance(account, second.cut, exit_books, feed, session_ready=True)
    account, result = closed.account, closed.closed
    assert result is not None and closed.outcome == "PAPER_CLOSED"
    assert account.position is None and account.risk.day_net == Decimal(250)
    assert result.fees == Decimal(400)
    assert result.net_pnl == Decimal(250) and result.comparison_net_pnl == Decimal(159)
    assert result.planned_exit_at == planned and result.exit.at == planned + timedelta(seconds=1)
    assert result.risk_entry.priced_performance_amount == Decimal(250)
    with pytest.raises(ValueError, match="requires an open position"):
        account.close(first, second, planned_exit_at=planned, reason="TIME")
