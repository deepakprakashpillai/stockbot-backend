"""Saved identity/projection readback checks independent of database availability."""

from uuid import uuid4

import pytest

from app.db.models.live import LiveTrialSession
from app.db.models.option_strategy import OptionStrategyInstance
from app.db.repositories.option_strategy import restore_option_strategy
from app.domain.live.errors import LiveDomainError
from app.domain.live.option_strategy import CHECKPOINT_VERSION, initial_checkpoint
from app.domain.live.values import canonical_hash
from tests.live.test_option_strategy import ScriptedAdapter, binding_for


def saved_records():
    binding = binding_for()
    checkpoint = initial_checkpoint(binding, ScriptedAdapter(binding))
    definition = {
        "algorithm": {
            "owner": binding.scope.owner,
            "fixture_only": True,
            "expanded_strategy": binding.model_dump(mode="json"),
        }
    }
    trial = LiveTrialSession(
        id=uuid4(),
        algorithm_version_id=binding.parameter_version_id,
        mode="PAPER",
        definition=definition,
        definition_hash=canonical_hash(definition),
        checkpoint=checkpoint.body(),
        checkpoint_hash=canonical_hash(checkpoint.body()),
        checkpoint_version=CHECKPOINT_VERSION,
        cursor=0,
        current_stream_id=None,
    )
    scope = binding.scope
    instance = OptionStrategyInstance(
        session_id=trial.id,
        owner=scope.owner,
        model=scope.model.value,
        index_name=scope.index.value,
        configuration=scope.configuration,
        expiry=scope.expiry,
        shadow=scope.shadow,
        identity=binding.model_dump(mode="json"),
        identity_hash=binding.digest,
    )
    return trial, instance, binding, checkpoint


def test_exact_saved_identity_and_state_restore():
    trial, instance, binding, checkpoint = saved_records()
    assert restore_option_strategy(trial, instance) == (binding, checkpoint)


@pytest.mark.parametrize(
    "field,value",
    [
        ("owner", "another-owner"),
        ("index_name", "SENSEX"),
        ("model", "MODEL4"),
        ("configuration", "other"),
        ("shadow", True),
        ("identity_hash", "f" * 64),
        ("session_id", uuid4()),
    ],
)
def test_relabelled_identity_cannot_restore(field, value):
    trial, instance, _, _ = saved_records()
    setattr(instance, field, value)
    with pytest.raises(LiveDomainError, match="identity"):
        restore_option_strategy(trial, instance)


def test_modified_checkpoint_is_rejected_even_when_json_is_well_formed():
    trial, instance, _, _ = saved_records()
    trial.checkpoint = trial.checkpoint | {"state_json": '{"events":99}'}
    with pytest.raises(LiveDomainError, match="hash"):
        restore_option_strategy(trial, instance)


def test_trial_and_checkpoint_cursor_cannot_drift_after_command():
    trial, instance, _, _ = saved_records()
    trial.cursor = 1
    with pytest.raises(LiveDomainError, match="bound session"):
        restore_option_strategy(trial, instance)


def test_expanded_identity_does_not_replace_legacy_checkpoint():
    trial, instance, _, _ = saved_records()
    trial.checkpoint_version = "stockbot.model2-paper-checkpoint.v1"
    with pytest.raises(LiveDomainError, match="identity"):
        restore_option_strategy(trial, instance)
