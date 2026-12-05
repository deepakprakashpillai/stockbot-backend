"""Exact parameter identity and draft-only policy binding with controlled stores."""

from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest

from app.application.live import option_creation
from app.application.live.option_creation import exact_version, selected_adapter, version_context
from app.db.models.live import LivePolicy
from app.domain.live.option_parameters import ExpandedParameters
from app.domain.live.policies import PolicyKind
from app.domain.live.values import canonical_hash
from tests.live.test_option_api import client_for
from tests.live.test_option_setups import NOW, prepared


def materials(shadow=False, model="MODEL6", configuration=None):
    parameters = ExpandedParameters(
        model=model,
        index="NIFTY",
        configuration=configuration or ("6A" if model == "MODEL6" else "5A-v0.2"),
        shadow=shadow,
    )
    adapter = selected_adapter(parameters)
    version = SimpleNamespace(
        id=uuid4(),
        archived=False,
        schema_version=1,
        algorithm_key=f"option_paper_{model.lower()}",
        code_version=adapter.adapter_identity[1],
        parameters=parameters.model_dump(mode="json"),
        creator_context=version_context("test-owner", parameters, adapter),
    )
    preparation = prepared()
    preparation.body["profile"] = {
        "index": "NIFTY",
        "spot_key": "NSE_INDEX|CONTROLLED_SPOT",
        "vix_key": "NSE_INDEX|CONTROLLED_VIX",
        "tick_factor": "0.01",
        "tick_reference": "controlled fixture",
    }
    identifiers = sorted([str(uuid4()), str(uuid4())])
    preparation.body["instrument_snapshot_ids"] = identifiers
    preparation.body_hash = canonical_hash(preparation.body)
    bodies = {
        PolicyKind.FEATURE: {"strategy_policy_hash": adapter.policy_hash},
        PolicyKind.CALENDAR: preparation.body["calendar"],
        PolicyKind.INSTRUMENT_MANIFEST: {"instrument_snapshot_ids": identifiers},
        PolicyKind.PAPER: {"version": "stockbot.option-paper.v1", "max_quote_age_ms": 30000},
    }
    policies = {
        kind: LivePolicy(
            id=uuid4(),
            kind=kind.value,
            version="controlled-review",
            body=body,
            body_hash=canonical_hash(body),
            fixture_only=False,
            approval_identity="controlled test approval",
            approval_source="test fixture only",
            approval_at=NOW - timedelta(seconds=1),
        )
        for kind, body in bodies.items()
    }
    session = MagicMock()
    session.scalars.return_value.all.return_value = [UUID(value) for value in identifiers]
    return version, preparation, policies, session


@pytest.mark.parametrize("shadow", [False, True])
def test_draft_pins_exact_real_feed_identity_without_starting(monkeypatch, shadow):
    version, preparation, policies, session = materials(shadow)
    created = {}

    def store(session, **kwargs):
        created.update(kwargs)
        return SimpleNamespace(id=uuid4(), state="CREATED", revision=1, definition_hash="a" * 64)

    def bind(session, trial, binding, adapter):
        adapter.initialize(binding)
        assert not binding.fixture_only and binding.parameter_version_id == version.id

    monkeypatch.setattr(option_creation, "create_trial", store)
    monkeypatch.setattr(option_creation, "bind_option_strategy", bind)
    result = option_creation.create_expanded_draft(
        session,
        owner="test-owner",
        version=version,
        preparation=preparation,
        expiry=date(2026, 12, 1),
        policies=policies,
        capital=Decimal(500000),
        now=NOW,
    )
    assert result["state"] == "CREATED" and result["started"] is False
    assert created["mode"] == ("SHADOW" if shadow else "PAPER")
    assert created["starting_capital"] == (None if shadow else Decimal(500000))
    assert created["algorithm_snapshot"]["option_execution"]["capital"] == "500000"
    assert not created["algorithm_snapshot"]["counted_trial"]
    session.commit.assert_not_called()


@pytest.mark.parametrize("change", ["owner", "code", "artifact", "archived", "parameter"])
def test_stale_foreign_or_changed_parameter_versions_are_rejected(change):
    version, _, _, _ = materials()
    if change == "owner":
        version.creator_context["owner"] = "another-owner"
    elif change == "code":
        version.code_version = "old-code"
    elif change == "artifact":
        version.creator_context["artifact_hash"] = "0" * 64
    elif change == "archived":
        version.archived = True
    else:
        version.parameters["configuration"] = "6B"
    with pytest.raises(ValueError):
        exact_version(version, "test-owner")


@pytest.mark.parametrize(
    "cause",
    [
        "fixture",
        "approval",
        "future_approval",
        "feature",
        "calendar",
        "quote_age",
        "manifest",
        "future_preparation",
        "capital",
    ],
)
def test_unapproved_or_mismatched_draft_inputs_fail_before_persist(monkeypatch, cause):
    version, preparation, policies, session = materials(shadow=True)
    if cause == "fixture":
        policies[PolicyKind.PAPER].fixture_only = True
    elif cause == "approval":
        policies[PolicyKind.FEATURE].approval_identity = None
    elif cause == "future_approval":
        policies[PolicyKind.PAPER].approval_at = NOW + timedelta(seconds=1)
    elif cause == "feature":
        policies[PolicyKind.FEATURE].body = {"strategy_policy_hash": "0" * 64}
    elif cause == "calendar":
        policies[PolicyKind.CALENDAR].body = {"other": "calendar"}
    elif cause == "quote_age":
        policies[PolicyKind.PAPER].body = {
            "version": "stockbot.option-paper.v1",
            "max_quote_age_ms": 60000,
        }
    elif cause == "manifest":
        session.scalars.return_value.all.return_value = []
    elif cause == "future_preparation":
        preparation.prepared_at = NOW + timedelta(seconds=1)
        preparation.body["prepared_at"] = preparation.prepared_at.isoformat()
        preparation.body_hash = canonical_hash(preparation.body)
    for policy in policies.values():
        policy.body_hash = canonical_hash(policy.body)
    store = MagicMock()
    monkeypatch.setattr(option_creation, "create_trial", store)
    with pytest.raises(ValueError):
        option_creation.create_expanded_draft(
            session,
            owner="test-owner",
            version=version,
            preparation=preparation,
            expiry=date(2026, 12, 1),
            policies=policies,
            capital=Decimal(0 if cause == "capital" else 500000),
            now=NOW,
        )
    store.assert_not_called()


@pytest.mark.parametrize(
    "changes",
    [
        {"model": "MODEL4"},
        {"model": "MODEL2"},
        {"index": "SENSEX"},
        {"index": "BANKNIFTY"},
        {"configuration": "6B", "shadow": False},
    ],
)
def test_version_selection_cannot_register_unsupported_or_shadow_only_primary(changes):
    with pytest.raises(ValueError):
        selected_adapter(
            ExpandedParameters(
                **({"model": "MODEL6", "index": "NIFTY", "configuration": "6A"} | changes)
            )
        )


@pytest.mark.parametrize("endpoint", ["", "/versions"])
def test_creation_preserves_mutation_feature_gate(endpoint):
    db = MagicMock()
    body = {
        "name": "Model 6",
        "parameters": {"model": "MODEL6", "index": "NIFTY", "configuration": "6A"},
    }
    if not endpoint:
        body = {
            name: str(uuid4())
            for name in (
                "algorithm_version_id",
                "preparation_id",
                "feature_policy_id",
                "calendar_policy_id",
                "instrument_manifest_id",
                "paper_policy_id",
            )
        }
        body.update(expiry="2026-12-01", starting_capital="500000")
    response = client_for(db, enabled=False).post(
        "/api/v1/option-trials" + endpoint,
        json=body,
        headers={"Origin": "http://localhost:5173", "Idempotency-Key": "creation-once"},
    )
    assert response.status_code == 409
    db.execute.assert_not_called()
