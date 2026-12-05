"""Disposable SQL acceptance for preparation visibility and scoped preflight conflicts."""

from dataclasses import replace
from datetime import timedelta

from sqlalchemy import func, select

from app.db.models.live import LiveTrialSession
from app.domain.live.option_strategy import OptionModel, OptionPosition, PositionStatus
from app.domain.live.values import canonical_hash
from app.infrastructure.live.option_preparation_store import save_option_preparation
from tests.live.test_option_api_postgres import db_client
from tests.live.test_option_preparation import DAY
from tests.live.test_option_preparation_postgres import collection
from tests.live.test_option_strategy import ScriptedAdapter, basket_for, binding_for
from tests.live.test_option_strategy_postgres import prepare_instance


def test_preparations_hide_other_owners_and_unavailable_future_revisions(
    postgres_factory, monkeypatch
):
    factory = postgres_factory
    source = collection(monkeypatch)
    with factory.begin() as session:
        now = session.scalar(select(func.clock_timestamp()))
        visible = replace(source, fetched_at=now - timedelta(minutes=1))
        first = save_option_preparation(session, visible, owner="test-owner", subscription_cap=2).id
        foreign = save_option_preparation(
            session, visible, owner="another-owner", subscription_cap=32
        ).id
        future = save_option_preparation(
            session,
            replace(source, fetched_at=now + timedelta(hours=1)),
            owner="test-owner",
            subscription_cap=32,
        ).id
    client = db_client(factory)
    response = client.get("/api/v1/option-trials/preparations", params={"day": DAY.isoformat()})
    assert response.status_code == 200
    assert [row["id"] for row in response.json()["items"]] == [str(first)]
    body = {
        "preparation_id": str(first),
        "model": "MODEL6",
        "configuration": "6A",
        "expiry": "2026-12-01",
    }
    headers = {"Origin": "http://localhost:5173"}
    response = client.post("/api/v1/option-trials/preflight", json=body, headers=headers)
    assert (
        response.status_code == 200
        and "SUBSCRIPTION_CAPACITY_EXCEEDED" in response.json()["blockers"]
    )
    assert not response.json()["can_start"]
    assert (
        client.post(
            "/api/v1/option-trials/preflight",
            json={**body, "preparation_id": str(foreign)},
            headers=headers,
        ).status_code
        == 404
    )
    response = client.post(
        "/api/v1/option-trials/preflight",
        json={**body, "preparation_id": str(future)},
        headers=headers,
    )
    assert (
        response.status_code == 200
        and "PREPARATION_NOT_YET_AVAILABLE" in response.json()["blockers"]
    )


def test_preflight_conflicts_keep_shadow_configuration_boundary(postgres_factory, monkeypatch):
    factory = postgres_factory
    source = collection(monkeypatch)
    with factory.begin() as session:
        prep_id = save_option_preparation(
            session, source, owner="test-owner", subscription_cap=32
        ).id
    binding = binding_for(shadow=True)
    binding = binding.model_copy(
        update={"scope": binding.scope.model_copy(update={"configuration": "6B"})}
    )
    basket = basket_for()
    trial_id, _, _ = prepare_instance(
        factory, OptionModel.MODEL6, strategy=(binding, ScriptedAdapter(binding), basket)
    )
    with factory.begin() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        # Controlled position projection for the SQL scope predicate; no fill
        # or real-feed accounting acceptance is implied by this fixture.
        position = OptionPosition(id=trial_id, basket=basket, status=PositionStatus.UNRESOLVED)
        trial.checkpoint = {**trial.checkpoint, "position": position.model_dump(mode="json")}
        trial.checkpoint_hash = canonical_hash(trial.checkpoint)
        trial.revision += 1
    client = db_client(factory)
    body = {
        "preparation_id": str(prep_id),
        "model": "MODEL6",
        "configuration": "6B",
        "expiry": "2026-12-01",
        "shadow": True,
    }
    headers = {"Origin": "http://localhost:5173"}
    response = client.post("/api/v1/option-trials/preflight", json=body, headers=headers)
    assert response.status_code == 200
    assert response.json()["existing_cycle_trial_id"] == str(trial_id)
    assert response.json()["unresolved_trial_id"] == str(trial_id)
    other = client.post(
        "/api/v1/option-trials/preflight", json={**body, "configuration": "6A"}, headers=headers
    )
    assert other.status_code == 200
    assert (
        other.json()["existing_cycle_trial_id"] is None
        and other.json()["unresolved_trial_id"] is None
    )
