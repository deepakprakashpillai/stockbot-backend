"""Expanded paper reducer contracts, with no provider or order side effects."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.domain.live.algorithm import IntentAction, State
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.option_strategy import (
    BasketRequest,
    OptionBasket,
    OptionCheckpoint,
    OptionIndex,
    OptionLeg,
    OptionModel,
    OptionPosition,
    OptionTransition,
    PositionStatus,
    StrategyBinding,
    StrategyScope,
    advance_checkpoint,
    initial_checkpoint,
)

EXPIRY = date(2026, 12, 1)


def binding_for(
    model=OptionModel.MODEL6, *, owner="test-owner", index=OptionIndex.NIFTY, shadow=False
):
    return StrategyBinding(
        scope=StrategyScope(
            owner=owner,
            model=model,
            index=index,
            configuration="primary",
            expiry=EXPIRY,
            shadow=shadow,
        ),
        parameter_version_id=uuid4(),
        code_version="fixture-v1",
        adapter_version="fixture-v1",
        state_schema="fixture.option-state.v1",
        policy_version="fixture-v1",
        policy_hash="a" * 64,
        artifact_hash="b" * 64,
        fixture_only=True,
    )


def basket_for(model=OptionModel.MODEL6):
    roles = [("PE", "SELL", 25000), ("PE", "BUY", 24500)]
    if model not in {OptionModel.MODEL6, OptionModel.MONTHLY_HEDGE}:
        roles += [("CE", "SELL", 25500), ("CE", "BUY", 25700)]
    return OptionBasket(
        legs=tuple(
            OptionLeg(
                snapshot_id=uuid4(),
                key=f"FIXTURE|{kind}-{strike}",
                expiry=EXPIRY,
                strike=Decimal(strike),
                option_type=kind,
                side=side,
                lot_size=65,
                tick_size=Decimal("0.05"),
            )
            for kind, side, strike in roles
        )
    )


def event_for(sequence=1):
    now = datetime(2026, 11, 30, 9, tzinfo=UTC) + timedelta(seconds=sequence)
    return InputEnvelope(
        stream_id=uuid4(),
        runtime_epoch=uuid4(),
        sequence=sequence,
        kind=InputKind.TIMER,
        instrument_key=None,
        source_at=None,
        received_at=now,
        available_at=now,
        ingress_monotonic_ns=sequence,
        connection_generation=1,
        origin=InputOrigin.SYSTEM,
        content_hash="c" * 64,
        payload={},
        quality=("FIXTURE_ONLY",),
    )


class ScriptedAdapter:
    def __init__(self, binding, *, request=None, fail=False):
        self.adapter_identity = binding.adapter_identity
        self.state_schema = binding.state_schema
        self.request = request
        self.fail = fail

    def initialize(self, binding):
        return State.freeze(self.state_schema, {"events": 0})

    def reduce(self, state, event, position):
        if self.fail:
            raise RuntimeError("private details must not enter durable failure reasons")
        return OptionTransition(
            state_json=State.freeze(state.schema, {"events": state.read()["events"] + 1}).body,
            reasons=("CONTROLLED_INPUT",),
            request=self.request,
        )


@pytest.mark.parametrize("model", list(OptionModel))
def test_requests_survive_checkpoint_roundtrip_without_becoming_fills(model):
    binding = binding_for(model)
    request = BasketRequest(
        id=uuid4(), position_id=uuid4(), action=IntentAction.ENTRY, basket=basket_for(model)
    )
    adapter = ScriptedAdapter(binding, request=request)
    updated, output = advance_checkpoint(
        binding, adapter, initial_checkpoint(binding, adapter), event_for()
    )
    restored = OptionCheckpoint.model_validate(json.loads(json.dumps(updated.body())))
    assert restored == updated
    assert restored.pending_request == request == output.request
    assert restored.position is None
    assert State(restored.state_schema, restored.state_json).read() == {"events": 1}


@pytest.mark.parametrize(
    "field,value",
    [
        ("owner", "other-owner"),
        ("model", OptionModel.MODEL4),
        ("index", OptionIndex.SENSEX),
        ("configuration", "other-configuration"),
        ("expiry", date(2026, 12, 8)),
        ("shadow", True),
    ],
)
def test_scope_changes_cannot_reuse_another_checkpoint(field, value):
    binding = binding_for()
    adapter = ScriptedAdapter(binding)
    prior = initial_checkpoint(binding, adapter)
    other = binding.model_copy(update={"scope": binding.scope.model_copy(update={field: value})})
    assert other.digest != binding.digest
    with pytest.raises(LiveDomainError, match="identity"):
        advance_checkpoint(other, ScriptedAdapter(other), prior, event_for())


@pytest.mark.parametrize("change", ["sequence", "stream", "epoch", "time", "fixture"])
def test_discontinuous_or_mixed_input_is_rejected(change):
    binding = binding_for()
    adapter = ScriptedAdapter(binding)
    first = event_for(2)
    prior, _ = advance_checkpoint(binding, adapter, initial_checkpoint(binding, adapter), first)
    later = replace(first, sequence=3, available_at=first.available_at + timedelta(seconds=1))
    if change == "sequence":
        later = first
    elif change == "stream":
        later = replace(later, stream_id=uuid4())
    elif change == "epoch":
        later = replace(later, runtime_epoch=uuid4())
    elif change == "time":
        later = replace(
            later,
            received_at=first.received_at - timedelta(seconds=1),
            available_at=first.available_at - timedelta(seconds=1),
        )
    else:
        later = replace(later, quality=())
    with pytest.raises(LiveDomainError, match="continuity"):
        advance_checkpoint(binding, adapter, prior, later)


@pytest.mark.parametrize("mutation", ["naked", "duplicate", "expiry", "lot", "wing"])
def test_baskets_reject_unprotected_or_mismatched_contracts(mutation):
    legs = list(basket_for(OptionModel.MODEL4).legs)
    if mutation == "naked":
        legs.pop()
    elif mutation == "duplicate":
        legs[1] = legs[0]
    elif mutation == "expiry":
        legs[1] = legs[1].model_copy(update={"expiry": date(2026, 12, 8)})
    elif mutation == "lot":
        legs[1] = legs[1].model_copy(update={"lot_size": 20})
    else:
        legs[1] = legs[1].model_copy(update={"strike": Decimal(25100)})
    with pytest.raises(ValidationError):
        OptionBasket(legs=tuple(legs))


@pytest.mark.parametrize("status", list(PositionStatus))
def test_held_positions_block_new_entry_and_restore_exactly(status):
    binding = binding_for()
    request = BasketRequest(
        id=uuid4(), position_id=uuid4(), action=IntentAction.ENTRY, basket=basket_for()
    )
    adapter = ScriptedAdapter(binding, request=request)
    prior = initial_checkpoint(binding, adapter).model_copy(
        update={
            "position": OptionPosition(id=uuid4(), basket=basket_for(), status=status),
        }
    )
    assert OptionCheckpoint.model_validate(prior.body()).position == prior.position
    with pytest.raises(LiveDomainError, match="CONTRACT_ERROR"):
        advance_checkpoint(binding, adapter, prior, event_for())


def test_duplicate_request_is_not_staged_twice():
    binding = binding_for()
    request = BasketRequest(
        id=uuid4(), position_id=uuid4(), action=IntentAction.ENTRY, basket=basket_for()
    )
    adapter = ScriptedAdapter(binding, request=request)
    first = event_for()
    prior, _ = advance_checkpoint(binding, adapter, initial_checkpoint(binding, adapter), first)
    with pytest.raises(LiveDomainError, match="CONTRACT_ERROR"):
        advance_checkpoint(binding, adapter, prior, replace(first, sequence=2))


def test_exit_references_exact_position_and_preserves_it_until_executor_fills():
    binding = binding_for()
    position = OptionPosition(id=uuid4(), basket=basket_for(), status=PositionStatus.OPEN)
    request = BasketRequest(
        id=uuid4(), position_id=position.id, action=IntentAction.EXIT, basket=position.basket
    )
    adapter = ScriptedAdapter(binding, request=request)
    prior = initial_checkpoint(binding, adapter).model_copy(update={"position": position})
    updated, _ = advance_checkpoint(binding, adapter, prior, event_for())
    assert updated.position == position
    assert updated.pending_request.action == IntentAction.EXIT
    adapter.request = request.model_copy(update={"position_id": uuid4()})
    with pytest.raises(LiveDomainError, match="CONTRACT_ERROR"):
        advance_checkpoint(binding, adapter, prior, event_for())


def test_reducer_failure_leaves_prior_state_unchanged():
    binding = binding_for()
    adapter = ScriptedAdapter(binding, fail=True)
    prior = initial_checkpoint(binding, adapter)
    with pytest.raises(LiveDomainError, match="CONTRACT_ERROR"):
        advance_checkpoint(binding, adapter, prior, event_for())
    assert State(prior.state_schema, prior.state_json).read() == {"events": 0}


def test_noncanonical_and_naive_state_is_rejected():
    binding = binding_for()
    with pytest.raises((LiveDomainError, ValueError)):
        OptionCheckpoint(
            identity_hash=binding.digest,
            state_schema=binding.state_schema,
            state_json=b'{ "x": 1 }',
        )
    with pytest.raises(ValueError, match="timezone"):
        OptionCheckpoint(
            identity_hash=binding.digest,
            state_schema=binding.state_schema,
            state_json=b"{}",
            available_at=datetime(2026, 1, 1),
        )
