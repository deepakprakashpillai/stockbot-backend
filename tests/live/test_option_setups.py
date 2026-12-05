"""Setup selection and causal, non-authorizing preflight checks."""

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.api.option_setups import inspect_preflight, setup_catalogue
from app.api.schemas.option_trials import OptionPreflightBody
from app.domain.live.option_strategy import OptionIndex, OptionModel
from app.domain.live.values import canonical_hash
from app.domain.model2.market import EXCHANGE_ZONE
from app.infrastructure.live.option_preparation import calendar_body
from app.infrastructure.live.option_preparation_store import PREPARATION_SCHEMA
from tests.live.test_option_api import client_for
from tests.live.test_option_market_inputs import calendar_for

NOW = datetime(2026, 11, 30, 8, tzinfo=EXCHANGE_ZONE)


def prepared(*, index=OptionIndex.NIFTY, day=NOW.date(), at=NOW, blockers=(), special=None):
    body = {
        "schema": PREPARATION_SCHEMA,
        "profile": {"index": index.value},
        "session_date": day.isoformat(),
        "prepared_at": at.isoformat(),
        "calendar": calendar_body(calendar_for(index, special=special)),
        "blockers": list(blockers),
        "required_instruments": 4,
        "subscription_cap": 32,
    }
    return SimpleNamespace(
        id=uuid4(),
        owner="test-owner",
        index_name=index.value,
        session_date=day,
        prepared_at=at,
        body=body,
        body_hash=canonical_hash(body),
    )


def inspect(
    preparation=None,
    *,
    now=NOW,
    existing=None,
    unresolved=None,
    enabled=True,
    lease=True,
    **updates,
):
    preparation = preparation or prepared()
    session = MagicMock()
    session.scalar.side_effect = [existing, unresolved]
    body = OptionPreflightBody(
        **(
            {
                "preparation_id": preparation.id,
                "model": "MODEL6",
                "configuration": "6A",
                "expiry": date(2026, 12, 1),
                "shadow": False,
            }
            | updates
        )
    )
    return inspect_preflight(
        session, "test-owner", body, preparation, now=now, enabled=enabled, lease_valid=lease
    )


def test_catalogue_uses_exact_registration_and_shadow_rules():
    rows = {row.model: row for row in setup_catalogue(OptionIndex.NIFTY)}
    assert {model for model, row in rows.items() if row.adapter_registered} == {
        OptionModel.MODEL2,
        OptionModel.MODEL4,
        OptionModel.MODEL5,
        OptionModel.MODEL6,
        OptionModel.MONTHLY_HEDGE,
    }
    model6 = rows[OptionModel.MODEL6]
    assert len(model6.artifact_hash) == len(model6.policy_hash) == 64
    assert [(row.configuration, row.shadow_required) for row in model6.configurations] == [
        ("6A", False),
        ("6B", True),
    ]
    # D01–D06 were answered on 2026-12-05; no setup waits on a partner decision.
    assert all(row.pending_decisions == [] for row in rows.values())
    assert all(row.public_start_supported == row.adapter_registered for row in rows.values())
    for index in (OptionIndex.SENSEX, OptionIndex.BANKNIFTY):
        assert not any(row.adapter_registered for row in setup_catalogue(index))
        assert all(row.pending_decisions == [] for row in setup_catalogue(index))


def test_local_selection_shows_sourced_schedule_without_authorizing_start():
    result = inspect()
    assert result.preparation_current and result.scope.owner == "test-owner"
    assert result.next_entry_at.hour == 15 and result.next_entry_at.minute == 20
    assert [row.attempt for row in result.scheduled_actions if row.kind == "ENTRY"] == [1, 2]
    assert "CONFIGURATION_NOT_AVAILABLE" not in result.blockers
    assert not result.can_create and not result.can_start
    assert "CAPTURE_TIME_ADMISSION_REQUIRED" in result.blockers
    assert "OPTION_BOOKS_NOT_EVALUATED" in result.blockers


@pytest.mark.parametrize(
    "updates,blocker",
    [
        ({"configuration": "6B"}, "CONFIGURATION_REQUIRES_SHADOW"),
        ({"configuration": "unknown"}, "CONFIGURATION_NOT_AVAILABLE"),
        ({"expiry": date(2026, 12, 2)}, "EXPIRY_NOT_LISTED"),
        ({"model": "MONTHLY_HEDGE"}, "EXPIRY_NOT_MONTHLY"),
    ],
)
def test_preflight_rejects_unsupported_scope_without_guessing_rules(updates, blocker):
    assert blocker in inspect(**updates).blockers


def test_shadow_feature_gate_lease_and_scoped_conflicts_are_independent():
    existing, unresolved = uuid4(), uuid4()
    result = inspect(
        configuration="6B",
        shadow=True,
        existing=existing,
        unresolved=unresolved,
        enabled=False,
        lease=False,
    )
    assert "CONFIGURATION_REQUIRES_SHADOW" not in result.blockers
    assert {
        "LIVE_TRIALS_DISABLED",
        "RUNTIME_LEASE_UNAVAILABLE",
        "STRATEGY_CYCLE_ALREADY_EXISTS",
        "SKIP_UNRESOLVED",
    } <= set(result.blockers)
    assert result.existing_cycle_trial_id == existing and result.unresolved_trial_id == unresolved


@pytest.mark.parametrize(
    "kind,blocker",
    [
        ("future", "PREPARATION_NOT_YET_AVAILABLE"),
        ("date", "PREPARATION_DATE_MISMATCH"),
        ("capacity", "SUBSCRIPTION_CAPACITY_EXCEEDED"),
        ("late", "ENTRY_WINDOWS_PASSED"),
        ("special", "SCHEDULE_REQUIRES_SKIP"),
    ],
)
def test_causal_preparation_and_session_restrictions(kind, blocker):
    kwargs = {}
    if kind == "future":
        kwargs["preparation"] = prepared(at=NOW + timedelta(hours=1))
    elif kind == "date":
        kwargs["now"] = NOW + timedelta(days=1)
    elif kind == "capacity":
        kwargs["preparation"] = prepared(blockers=(blocker,))
    elif kind == "late":
        kwargs["now"] = NOW.replace(hour=16)
    else:
        kwargs["preparation"] = prepared(special=NOW.date())
    assert blocker in inspect(**kwargs).blockers


def test_preparation_hash_and_owner_are_verified():
    preparation = prepared()
    preparation.owner = "another-owner"
    with pytest.raises(ValueError, match="owner"):
        inspect(preparation)
    preparation.owner = "test-owner"
    preparation.body["subscription_cap"] = 999
    with pytest.raises(ValueError, match="identity"):
        inspect(preparation)


def test_static_setup_and_preparation_routes_are_authenticated():
    for suffix in ("setups", "preparations"):
        assert (
            client_for(authenticated=False).get("/api/v1/option-trials/" + suffix).status_code
            == 401
        )
    response = client_for().get("/api/v1/option-trials/setups?index=NIFTY")
    assert response.status_code == 200 and len(response.json()["items"]) == 5


def test_preflight_hides_foreign_preparations_and_rejects_owner_override():
    db = MagicMock()
    db.get.return_value = prepared()
    db.get.return_value.owner = "another-owner"
    client = client_for(db)
    body = {
        "preparation_id": str(uuid4()),
        "model": "MODEL6",
        "configuration": "6A",
        "expiry": "2026-12-01",
    }
    headers = {"Origin": "http://localhost:5173"}
    assert (
        client.post("/api/v1/option-trials/preflight", json=body, headers=headers).status_code
        == 404
    )
    assert (
        client.post(
            "/api/v1/option-trials/preflight",
            json={**body, "owner": "another-owner"},
            headers=headers,
        ).status_code
        == 422
    )
    db.commit.assert_not_called()


def test_owned_http_preflight_and_preparation_readback_do_not_write():
    preparation = prepared()
    db = MagicMock()
    db.get.side_effect = [preparation, None]
    db.scalar.side_effect = [NOW, None, None]
    response = client_for(db).post(
        "/api/v1/option-trials/preflight",
        json={
            "preparation_id": str(preparation.id),
            "model": "MODEL6",
            "configuration": "6A",
            "expiry": "2026-12-01",
        },
        headers={"Origin": "http://localhost:5173"},
    )
    assert response.status_code == 200
    assert response.json()["preparation_current"] and not response.json()["can_start"]
    db.commit.assert_not_called()
    db.add.assert_not_called()
    db = MagicMock()
    db.scalar.side_effect = [NOW, preparation, None, None]
    response = client_for(db).get("/api/v1/option-trials/preparations?day=2026-11-30")
    assert response.status_code == 200
    assert [row["id"] for row in response.json()["items"]] == [str(preparation.id)]
    db.commit.assert_not_called()


def fake_policy(kind):
    return SimpleNamespace(
        id=uuid4(),
        kind=kind.value,
        version="controlled-unit-policy",
        body_hash="0" * 64,
        approval_identity="Controlled unit fixture, not production approval",
        approval_at=NOW - timedelta(minutes=1),
    )


def test_readiness_separates_deferred_admission_from_blocking_checks():
    result = inspect()
    assert result.can_create is False and result.can_start is False
    assert result.readiness.deferred_to_start == [
        "DRAFT_VERSION_AND_APPROVED_POLICIES_REQUIRED",
        "CAPTURE_TIME_ADMISSION_REQUIRED",
        "OPTION_BOOKS_NOT_EVALUATED",
    ]
    # No approved policy exists in the mocked database, so the setup cannot be drafted.
    assert not result.readiness.eligible
    assert set(result.readiness.blocking) == {
        "NO_APPROVED_PAPER_POLICY",
        "NO_APPROVED_FEATURE_POLICY",
        "NO_APPROVED_INSTRUMENT_MANIFEST_POLICY",
        "NO_APPROVED_CALENDAR_POLICY",
    }
    assert result.policy_candidates.selection is None


def test_readiness_is_eligible_only_with_unique_policies_and_no_blockers(monkeypatch):
    from app.api import option_setups
    from app.domain.live.policies import PolicyKind

    found = {kind: [fake_policy(kind)] for kind in PolicyKind}
    monkeypatch.setattr(option_setups, "approved_policy_candidates", lambda *a, **k: found)
    result = inspect()
    assert result.readiness.eligible and result.readiness.blocking == []
    assert result.policy_candidates.selection == {
        "feature_policy_id": found[PolicyKind.FEATURE][0].id,
        "calendar_policy_id": found[PolicyKind.CALENDAR][0].id,
        "instrument_manifest_id": found[PolicyKind.INSTRUMENT_MANIFEST][0].id,
        "paper_policy_id": found[PolicyKind.PAPER][0].id,
    }
    found[PolicyKind.PAPER].append(fake_policy(PolicyKind.PAPER))
    result = inspect()
    # Two paper policies match: still eligible, but the operator must choose.
    assert result.readiness.eligible and result.policy_candidates.selection is None
    assert len(result.policy_candidates.paper) == 2
    blocked = inspect(lease=False)
    assert not blocked.readiness.eligible
    assert blocked.readiness.blocking == ["RUNTIME_LEASE_UNAVAILABLE"]


def test_answered_partner_decisions_no_longer_block_model4(monkeypatch):
    from app.api import option_setups
    from app.domain.live.policies import PolicyKind

    found = {kind: [fake_policy(kind)] for kind in PolicyKind}
    monkeypatch.setattr(option_setups, "approved_policy_candidates", lambda *a, **k: found)
    result = inspect(model="MODEL4", configuration="primary_150")
    assert not any(code.endswith("_UNRESOLVED") for code in result.blockers)
    assert not any(code.endswith("_UNRESOLVED") for code in result.readiness.blocking)
