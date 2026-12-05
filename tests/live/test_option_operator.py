from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest

from app.application.live.option_execution_checkpoint import OptionExecutionCheckpoint
from app.domain.live.algorithm import IntentAction
from app.domain.live.events import InputKind
from app.domain.live.option_execution import OptionAccount
from app.domain.live.option_operator import FlattenCommand, plan_paper_flatten
from app.domain.live.option_strategy import PositionStatus
from app.infrastructure.live import option_execution_store
from tests.live.test_option_execution import NOW, attempt, books, event, filled
from tests.live.test_option_execution_store import store_for


def command(**updates):
    return FlattenCommand(
        **(
            {
                "principal": "test-owner",
                "idempotency_key": "operator-1",
                "expected_revision": 1,
                "reason": "Close this paper position",
            }
            | updates
        )
    )


@pytest.mark.parametrize("legs,hedge", [(2, False), (2, True), (4, False)])
def test_flatten_pins_the_original_basket_and_one_lot_without_entry_limits(legs, hedge):
    entry = filled(attempt(legs, hedge=hedge))
    account = OptionAccount().apply(entry)
    action, request = plan_paper_flatten(
        account,
        None,
        command=command(),
        command_id=uuid4(),
        requested_at=NOW + timedelta(seconds=9),
        at=NOW + timedelta(seconds=10),
        position_status=PositionStatus.OPEN,
    )
    assert request.action == IntentAction.EXIT and request.basket == entry.request.basket
    assert request.entry_acceptance is None
    assert [leg.lot_size for leg in request.basket.legs] == [65] * legs
    assert action.status == "ACTIVE" and action.requested_at < action.applied_at
    _, duplicate = plan_paper_flatten(
        account,
        None,
        command=command(idempotency_key="another-key"),
        command_id=uuid4(),
        requested_at=NOW + timedelta(seconds=9),
        at=NOW + timedelta(seconds=10),
        position_status=PositionStatus.OPEN,
    )
    assert duplicate.id == request.id


def test_existing_exit_is_adopted_without_replacing_its_id_or_trigger():
    entry = filled(attempt())
    old = entry.request.model_copy(
        update={
            "id": uuid4(),
            "action": IntentAction.EXIT,
            "scheduled_at": NOW + timedelta(seconds=2),
        }
    )
    action, request = plan_paper_flatten(
        OptionAccount().apply(entry),
        old,
        command=command(),
        command_id=uuid4(),
        requested_at=NOW + timedelta(seconds=9),
        at=NOW + timedelta(seconds=10),
        position_status=PositionStatus.OPEN,
    )
    assert request is None and action.exit_request_id == old.id
    assert old.scheduled_at == NOW + timedelta(seconds=2)


@pytest.mark.parametrize("status", [PositionStatus.AWAITING_SETTLEMENT, PositionStatus.UNRESOLVED])
def test_expired_positions_wait_for_official_settlement_instead_of_a_fake_exit(status):
    entry = filled(attempt())
    action, request = plan_paper_flatten(
        OptionAccount().apply(entry),
        None,
        command=command(),
        command_id=uuid4(),
        requested_at=NOW,
        at=NOW + timedelta(seconds=10),
        position_status=status,
    )
    assert action.status == "AWAITING_SETTLEMENT" and request is None


def test_empty_account_flattens_without_a_fill_and_unrelated_exits_are_rejected():
    pending = attempt()
    action, request = plan_paper_flatten(
        OptionAccount(),
        pending.request,
        command=command(),
        command_id=uuid4(),
        requested_at=NOW,
        at=NOW,
        position_status=None,
    )
    assert action.status == "NO_POSITION" and request is None
    entry = filled(pending)
    with pytest.raises(ValueError, match="unrelated"):
        plan_paper_flatten(
            OptionAccount().apply(entry),
            pending.request,
            command=command(),
            command_id=uuid4(),
            requested_at=NOW,
            at=NOW + timedelta(seconds=2),
            position_status=PositionStatus.OPEN,
        )


def test_manual_fill_runs_while_strategy_paused_and_records_fees_once(monkeypatch):
    store, _, checkpoint, pending = store_for()
    entry = filled(pending)
    store.state = replace(
        store.state, account=store.state.account.apply(entry), signal_complete=True
    )
    source = replace(event(10, 10), quality=("FIXTURE_ONLY",))
    store.flatten(
        command(),
        uuid4(),
        source,
        requested_at=NOW + timedelta(seconds=9),
        position_status=PositionStatus.OPEN,
    )
    request = store.request
    activation = replace(
        event(11, 10.01, InputKind.INTENT_ACTIVATION),
        payload={"trial_id": str(store.trial.id), "intent_id": str(request.id)},
        system_event_key=store.activation_key(request),
        quality=("FIXTURE_ONLY",),
    )
    store.advance(activation, None, trading_enabled=False)
    views = books(pending, 12, 11, closing=True)
    update = event(12, 11, InputKind.QUOTE_PATCH)
    monkeypatch.setattr(
        option_execution_store, "model2_books", lambda *args, **kwargs: (views, update, 0)
    )
    store.advance(update, None, trading_enabled=False)
    assert store.state.account.entry is not None
    saved = store.project(checkpoint).model_copy(update={"sequence": 12})
    cuts = {
        row.sequence: row
        for row in (entry.initial.cut, entry.final.cut, source, activation, update)
    }
    restored = OptionExecutionCheckpoint.restore(saved.execution, cuts.__getitem__, cursor=12)
    assert restored.operator_flatten == store.state.operator_flatten
    store.state = restored
    store.advance(event(13, 12), None, trading_enabled=False)
    assert store.state.account.entry is None and len(store.state.account.trades) == 1
    assert store.state.account.trades[0].net_pnl == 125
    assert store.state.operator_flatten.status == "CLOSED"
    assert "OPERATOR_PAPER_FLATTEN_CLOSED" in store.notices
    store.advance(event(14, 12.1), None, trading_enabled=False)
    assert len(store.state.account.trades) == 1


def test_manual_flatten_does_not_bypass_bad_books_or_exit_timeout_alert(monkeypatch):
    store, _, _, pending = store_for()
    entry = filled(pending)
    store.state = replace(store.state, account=store.state.account.apply(entry))
    source = replace(event(10, 10), quality=("FIXTURE_ONLY",))
    store.flatten(command(), uuid4(), source, requested_at=NOW, position_status=PositionStatus.OPEN)
    request = store.request
    activation = replace(
        event(11, 10.01, InputKind.INTENT_ACTIVATION),
        payload={"trial_id": str(store.trial.id), "intent_id": str(request.id)},
        system_event_key=store.activation_key(request),
        quality=("FIXTURE_ONLY",),
    )
    store.advance(activation, None, trading_enabled=False)
    monkeypatch.setattr(
        option_execution_store, "model2_books", lambda *args, **kwargs: ({}, None, 0)
    )
    store.advance(event(12, 311), None, trading_enabled=False)
    assert store.state.account.entry == entry and store.fill is None
    assert store.state.attempt is not None and store.state.attempt.exit_alerted
    assert "PAPER_EXIT_DELAY_ALERT" in store.notices


def test_flatten_cancels_pending_entry_and_finalizes_the_signal():
    store, _, _, pending = store_for()
    store.stage(pending.request, event(1, 0))
    store.flatten(command(), uuid4(), event(2, 1), requested_at=NOW, position_status=None)
    assert store.request is None and store.state.account.entry is None
    assert store.state.signal_complete and store.state.operator_flatten.status == "NO_POSITION"
    assert store.fill is None


@pytest.mark.parametrize(
    "changes",
    [{"reason": ""}, {"principal": " "}, {"expected_revision": -1}, {"idempotency_key": ""}],
)
def test_operator_request_requires_auditable_identity_and_reason(changes):
    with pytest.raises(ValueError):
        command(**changes)
