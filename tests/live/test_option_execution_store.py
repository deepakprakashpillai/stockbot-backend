from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.db.models.live import LiveInputEvent, LiveInstrumentSnapshot, LivePolicy
from app.domain.live.algorithm import IntentAction
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputKind
from app.domain.live.values import canonical_hash
from app.infrastructure.live import option_execution_store
from app.infrastructure.live.option_execution_store import OptionExecutionStore
from tests.live.test_option_execution import NOW, attempt, books, event, filled
from tests.live.test_option_strategy_restore import saved_records


def store_for(pending=None):
    pending = pending or attempt()
    pending = replace(
        pending,
        request=pending.request.model_copy(
            update={
                "basket": pending.request.basket.model_copy(
                    update={
                        "legs": tuple(
                            leg.model_copy(update={"key": leg.key.replace("TEST|", "FIXTURE|")})
                            for leg in pending.request.basket.legs
                        )
                    }
                )
            }
        ),
    )
    trial, instance, binding, checkpoint = saved_records()
    policy = LivePolicy(
        id=uuid4(),
        kind="PAPER",
        fixture_only=True,
        body={"version": "stockbot.option-paper.v1", "max_quote_age_ms": 30000},
    )
    policy.body_hash = canonical_hash(policy.body)
    trial.paper_policy_id = policy.id
    trial.starting_capital = Decimal(500000)
    trial.definition["algorithm"]["option_execution"] = {
        "policy_id": str(policy.id),
        "policy_hash": policy.body_hash,
        "capital": "500000",
        "fixture_window": [
            (NOW - timedelta(hours=1)).isoformat(),
            (NOW + timedelta(hours=1)).isoformat(),
        ],
    }
    records = {(LivePolicy, policy.id): policy}
    for leg in pending.request.basket.legs:
        records[(LiveInstrumentSnapshot, leg.snapshot_id)] = LiveInstrumentSnapshot(
            id=leg.snapshot_id,
            provider_key=leg.key,
            expiry=leg.expiry,
            lot_size=leg.lot_size,
            tick_size=leg.tick_size,
            instrument_type=leg.option_type,
            raw_metadata={},
            content_hash=canonical_hash({}),
        )
    session = MagicMock()
    session.scalar.return_value = None
    session.get.side_effect = lambda model, key: records.get((model, key))
    return OptionExecutionStore(session, trial, binding, checkpoint), records, checkpoint, pending


def test_unresolved_sibling_blocks_only_entry_and_does_not_stage_an_intent():
    store, _, checkpoint, pending = store_for()
    store.session.scalar.return_value = uuid4()
    store.stage(pending.request, event(1, 0))
    assert store.request is None and store.state.outcome == "SKIP_UNRESOLVED"
    assert store.state.signal_complete and store.staged is None
    assert store.notices == ["SKIP_UNRESOLVED"]


def activate(store, pending, sequence=2, seconds=0):
    source = replace(event(1, 0), quality=("FIXTURE_ONLY",))
    store.stage(pending.request, source)
    activation = replace(
        event(sequence, seconds, InputKind.INTENT_ACTIVATION),
        payload={"trial_id": str(store.trial.id), "intent_id": str(pending.request.id)},
        system_event_key=f"option-intent-activation:{pending.request.id}",
        quality=("FIXTURE_ONLY",),
    )
    store.advance(activation, None)
    assert store.state.attempt is not None and store.state.pending is None
    return activation


def test_request_stays_pending_until_its_exact_committed_activation():
    store, _, checkpoint, pending = store_for()
    store.stage(pending.request, event(1, 0))
    assert store.project(checkpoint).pending_request == pending.request
    assert store.state.account.entry is None
    wrong = replace(
        event(2, 0, InputKind.INTENT_ACTIVATION),
        payload={"trial_id": str(uuid4()), "intent_id": str(pending.request.id)},
        quality=("FIXTURE_ONLY",),
        system_event_key=f"option-intent-activation:{pending.request.id}",
    )
    with pytest.raises(LiveDomainError, match="activation"):
        store.advance(wrong, None)


def test_execution_restores_pending_source_by_exact_journal_reference():
    store, records, checkpoint, pending = store_for()
    source = event(1, 0)
    store.stage(pending.request, source)
    row = MagicMock()
    records[(LiveInputEvent, source.sequence)] = row
    checkpoint = store.project(checkpoint).model_copy(update={"sequence": 1})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(option_execution_store, "as_envelope", lambda saved: source)
        restored = OptionExecutionStore(store.session, store.trial, store.binding, checkpoint)
    assert restored.state == store.state and restored.request == pending.request


@pytest.mark.parametrize("fault", ["policy", "lot", "snapshot", "future_schedule"])
def test_execution_rejects_wrong_policy_contract_or_schedule(fault):
    store, records, checkpoint, pending = store_for()
    if fault == "policy":
        records[(LivePolicy, store.settings.policy_id)].body_hash = "f" * 64
        with pytest.raises(LiveDomainError, match="policy"):
            OptionExecutionStore(store.session, store.trial, store.binding, checkpoint)
        return
    leg = pending.request.basket.legs[0]
    if fault == "lot":
        records[(LiveInstrumentSnapshot, leg.snapshot_id)].lot_size += 1
    elif fault == "snapshot":
        del records[(LiveInstrumentSnapshot, leg.snapshot_id)]
    else:
        pending = replace(
            pending,
            request=pending.request.model_copy(update={"scheduled_at": NOW + timedelta(seconds=1)}),
        )
    with pytest.raises(LiveDomainError):
        store.stage(pending.request, event(1, 0))


def test_expired_activation_preserves_signal_for_one_recalculated_retry():
    store, _, _, pending = store_for()
    store.stage(pending.request, event(1, 0))
    store.advance(event(2, 60), None)
    assert store.request is None and store.state.retry.at == NOW + timedelta(minutes=5)
    retry = pending.request.model_copy(
        update={"id": uuid4(), "scheduled_at": NOW + timedelta(minutes=5), "attempt_number": 2}
    )
    with pytest.raises(LiveDomainError, match="signal"):
        store.stage(retry.model_copy(update={"position_id": uuid4()}), event(3, 300))
    store.stage(retry, event(3, 300))
    assert store.state.pending.request == retry and store.state.retry is None
    store.advance(event(4, 360), None)
    assert store.state.outcome == "SKIP_LEGS" and store.state.retry is None


def test_qualified_two_leg_fill_updates_projection_and_reuses_shared_ledger(monkeypatch):
    store, _, checkpoint, pending = store_for()
    activate(store, pending)
    feed = event(3, 0, InputKind.QUOTE_PATCH)
    views = books(pending, 3, 0)
    monkeypatch.setattr(
        option_execution_store, "model2_books", lambda *args, **kwargs: (views, feed, 0)
    )
    store.advance(event(4, 0), None)
    assert store.state.account.entry is None
    store.advance(event(5, 1), None)
    assert store.fill is not None and store.state.account.entry is not None
    projection = store.project(checkpoint)
    assert (
        projection.position.id == pending.request.position_id and projection.pending_request is None
    )
    assert store.fill_outputs()["cash_flow"] == "650"
    wrong_book = replace(feed, instrument_key="FOREIGN")
    monkeypatch.setattr(store, "observation", lambda sequence: wrong_book)
    request = pending.request
    store.session.execute.return_value.mappings.return_value.one_or_none.return_value = {
        "position_id": request.position_id,
        "policy_id": store.settings.policy_id,
        "stream_id": feed.stream_id,
        "action": "ENTRY",
        "legs": option_execution_store._legs(request),
        "legs_hash": canonical_hash(option_execution_store._legs(request)),
        "source_sequence": 1,
        "expires_at": NOW + timedelta(seconds=60),
    }
    persist = MagicMock()
    monkeypatch.setattr(option_execution_store, "persist_paper_fill", persist)
    with pytest.raises(LiveDomainError, match="book"):
        store._persist_fill(store.fill)
    persist.assert_not_called()


def test_exit_has_no_entry_deadline_and_keeps_latched_trigger(monkeypatch):
    store, _, _, pending = store_for()
    store.state = replace(store.state, account=store.state.account.apply(filled(pending)))
    request = pending.request.model_copy(update={"id": uuid4(), "action": IntentAction.EXIT})
    store.stage(request, event(8, 2))
    activation = replace(
        event(9, 900, InputKind.INTENT_ACTIVATION),
        payload={"trial_id": str(store.trial.id), "intent_id": str(request.id)},
        system_event_key=f"option-intent-activation:{request.id}",
        quality=("FIXTURE_ONLY",),
    )
    store.advance(activation, None)
    monkeypatch.setattr(
        option_execution_store, "model2_books", lambda *args, **kwargs: ({}, None, 0)
    )
    store.advance(event(10, 901), None)
    assert store.state.attempt is not None and store.state.attempt.trigger_at == NOW + timedelta(
        seconds=2
    )
    assert store.notices.count("PAPER_EXIT_DELAY_ALERT") == 1
    store.advance(event(11, 902), None)
    assert store.notices.count("PAPER_EXIT_DELAY_ALERT") == 1
