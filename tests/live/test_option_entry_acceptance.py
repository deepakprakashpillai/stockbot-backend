from dataclasses import replace
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.application.live.option_execution_checkpoint import OptionExecutionCheckpoint
from app.domain.live.algorithm import IntentAction
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.option_execution import OptionAccount, assess_entry
from app.domain.live.option_strategy import BasketRequest, EntryAcceptance, OptionIndex, OptionModel
from app.domain.live.quotes import QuoteField, QuotePatch
from app.infrastructure.live import option_execution_store
from tests.live.test_option_execution import NOW, attempt, books, event, filled
from tests.live.test_option_execution_store import activate, store_for


def with_limits(pending, **limits):
    return replace(
        pending,
        request=pending.request.model_copy(update={"entry_acceptance": EntryAcceptance(**limits)}),
    )


def final_step(pending):
    views = books(pending)
    feed = event(2, 0, InputKind.QUOTE_PATCH)
    first = pending.advance(event(3, 0), views, feed, session_ready=True)
    assert first.attempt is not None
    return first.attempt.advance(event(4, 1), views, feed, session_ready=True)


@pytest.mark.parametrize("minimum,rejection", [("10", None), ("10.01", "SKIP_CREDIT")])
def test_minimum_credit_uses_final_cash_points_and_includes_exact_boundary(minimum, rejection):
    pending = with_limits(attempt(), kind="CREDIT", minimum_credit_points=minimum)
    step = final_step(pending)
    assert step.assessment.cash_points == Decimal(10)
    assert step.assessment.rejection == rejection
    assert step.assessment.initial_midpoints == (Decimal("15.5"), Decimal("4.5"))
    assert step.assessment.final_spreads == (Decimal(1), Decimal(1))
    assert (step.fill is None) == (rejection is not None)
    assert step.attempt is None and step.retry_at is None


@pytest.mark.parametrize("cap,rejection", [("32050", None), ("32049.99", "SKIP_MAXLOSS")])
def test_maximum_loss_includes_round_trip_fees_and_exact_boundary(cap, rejection):
    pending = with_limits(
        attempt(), kind="CREDIT", minimum_credit_points="0.5", maximum_loss_inr=cap
    )
    step = final_step(pending)
    assert step.assessment.maximum_loss_inr == Decimal(32050)
    assert step.assessment.rejection == rejection and step.retry_at is None


@pytest.mark.parametrize("flag,expected", [("32050", ()), ("12500", ("MAXLOSS_OVER",))])
def test_flag_only_loss_threshold_keeps_the_trade(flag, expected):
    pending = with_limits(
        attempt(), kind="CREDIT", minimum_credit_points="0.5", flag_maximum_loss_above_inr=flag
    )
    step = final_step(pending)
    assert step.fill is not None and step.assessment.flags == expected
    assert OptionAccount().apply(step.fill).entry is not None


@pytest.mark.parametrize("cap,rejection", [(None, None), ("12", None), ("11.99", "SKIP_DEBIT")])
def test_debit_hedge_uses_actual_debit_without_inventing_a_limit(cap, rejection):
    pending = with_limits(attempt(hedge=True), kind="DEBIT", maximum_debit_points=cap)
    step = final_step(pending)
    assert step.assessment.cash_points == Decimal(-12)
    assert step.assessment.rejection == rejection
    assert (step.fill is not None) == (rejection is None)


def test_adverse_repricing_rejects_credit_without_booking_or_retry(monkeypatch):
    store, _, checkpoint, pending = store_for()
    pending = with_limits(pending, kind="CREDIT", minimum_credit_points="10")
    activate(store, pending)
    store.staged = None  # The request was staged in the previous committed transaction.
    original = books(pending, 3)
    current = dict(original)
    key = pending.request.basket.legs[0].key
    current[key] = current[key].apply(
        QuotePatch(
            key,
            NOW,
            InputOrigin.WS_UPDATE,
            {
                QuoteField.BID_PRICE: Decimal("14.95"),
                QuoteField.ASK_PRICE: Decimal(16),
                QuoteField.BID_UNITS: 65,
                QuoteField.ASK_UNITS: 65,
            },
        ),
        5,
    )
    monkeypatch.setattr(
        option_execution_store,
        "model2_books",
        lambda *a, **k: (original, event(3, 0, InputKind.QUOTE_PATCH), 0),
    )
    store.advance(event(4, 0), None)
    monkeypatch.setattr(
        option_execution_store,
        "model2_books",
        lambda *a, **k: (current, event(5, 0.5, InputKind.QUOTE_PATCH), 0),
    )
    store.advance(event(6, 1), None)
    assert store.fill is None and store.state.account == OptionAccount()
    assert store.state.outcome == "SKIP_CREDIT" and store.state.retry is None
    assert store.request is None and store.state.signal_complete
    assert store.fill_outputs()["cash_points"] == "9.95"
    assert store.fill_outputs()["filled"] is False
    projection = store.project(checkpoint)
    assert projection.position is None and projection.pending_request is None
    store.persist(None)  # No fill/ledger write on rejection.
    sql = [str(call.args[0]) for call in store.session.execute.call_args_list]
    assert any("state='REJECTED'" in statement for statement in sql)
    assert not any(
        "paper_fills" in statement or "paper_ledger_entries" in statement for statement in sql
    )
    for position_id in (pending.request.position_id, uuid4()):
        with pytest.raises(LiveDomainError, match="finalized"):
            store.stage(
                pending.request.model_copy(update={"id": uuid4(), "position_id": position_id}),
                event(7, 300),
            )


def test_account_rejects_bypassing_acceptance_and_checkpoint_retains_rejection():
    candidate = filled(attempt())
    rejected = replace(
        candidate,
        request=candidate.request.model_copy(
            update={"entry_acceptance": EntryAcceptance(kind="CREDIT", minimum_credit_points="11")}
        ),
    )
    with pytest.raises(ValueError, match="acceptance"):
        OptionAccount().apply(rejected)
    saved = OptionExecutionCheckpoint(
        OptionAccount(),
        None,
        entry_assessment=assess_entry(rejected),
        entry_signal_id=rejected.request.position_id,
        signal_complete=True,
    )
    restored = OptionExecutionCheckpoint.restore(saved.snapshot(), lambda n: None, cursor=0)
    assert restored == saved and restored.entry_assessment.rejection == "SKIP_CREDIT"


@pytest.mark.parametrize("model", [OptionModel.MODEL5, OptionModel.MODEL6])
def test_models_five_and_six_cannot_request_rupee_loss_skips(model):
    store, _, _, pending = store_for()
    store.binding = store.binding.model_copy(
        update={"scope": store.binding.scope.model_copy(update={"model": model})}
    )
    pending = with_limits(
        pending, kind="CREDIT", minimum_credit_points="0.5", maximum_loss_inr="12500"
    )
    with pytest.raises(LiveDomainError, match="cannot impose"):
        store.stage(pending.request, event(1, 0))


def test_real_nifty_limits_cannot_weaken_model_two_or_choose_unresolved_rules():
    store, _, _, pending = store_for()
    store.binding = store.binding.model_copy(
        update={
            "fixture_only": False,
            "scope": store.binding.scope.model_copy(update={"model": OptionModel.MODEL2}),
        }
    )
    request = pending.request.model_copy(
        update={
            "entry_acceptance": EntryAcceptance(
                kind="CREDIT", minimum_credit_points="12", maximum_loss_inr="12500"
            )
        }
    )
    store._validate_entry_limits(request)
    with pytest.raises(LiveDomainError, match="frozen"):
        store._validate_entry_limits(
            request.model_copy(
                update={
                    "entry_acceptance": EntryAcceptance(kind="CREDIT", minimum_credit_points="12")
                }
            )
        )
    store.binding = store.binding.model_copy(
        update={"scope": store.binding.scope.model_copy(update={"model": OptionModel.MODEL4})}
    )
    with pytest.raises(LiveDomainError, match="D04"):
        store._validate_entry_limits(request)
    store.binding = store.binding.model_copy(
        update={"scope": store.binding.scope.model_copy(update={"index": OptionIndex.BANKNIFTY})}
    )
    with pytest.raises(LiveDomainError, match="SCALED"):
        store._validate_entry_limits(request)


@pytest.mark.parametrize(
    "values",
    [
        {"kind": "CREDIT"},
        {"kind": "CREDIT", "minimum_credit_points": "NaN"},
        {"kind": "CREDIT", "minimum_credit_points": "-1"},
        {"kind": "DEBIT", "minimum_credit_points": "1"},
        {"kind": "DEBIT", "maximum_debit_points": "Infinity"},
    ],
)
def test_invalid_limits_are_rejected(values):
    with pytest.raises(ValidationError):
        EntryAcceptance(**values)


def test_entry_limits_cannot_be_attached_to_an_exit():
    request = attempt().request.model_dump(mode="json")
    with pytest.raises(ValidationError, match="cannot restrict"):
        BasketRequest.model_validate(
            request
            | {
                "action": IntentAction.EXIT,
                "entry_acceptance": {"kind": "CREDIT", "minimum_credit_points": "12"},
            }
        )
