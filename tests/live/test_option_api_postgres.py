"""Expanded HTTP ownership, pagination and durable controls on disposable PostgreSQL."""

from datetime import timedelta
from uuid import uuid4

from app.api.dependencies import get_db_session
from app.api.v1 import option_trials
from app.db.models.live import LiveTrialSession
from app.domain.live.option_strategy import OptionModel
from app.infrastructure.live.option_operator_store import queue_paper_flatten
from tests.live.test_model6_paper import NOW
from tests.live.test_model6_runtime_postgres import put_position
from tests.live.test_option_api import client_for
from tests.live.test_option_strategy import ScriptedAdapter, basket_for, binding_for
from tests.live.test_option_strategy_postgres import prepare_instance

HEADERS = {"Origin": "http://localhost:5173", "Idempotency-Key": "api-command-once"}


def db_client(factory):
    client = client_for()

    def database():
        with factory() as session:
            yield session

    client.app.dependency_overrides[get_db_session] = database
    return client


def test_saved_session_pages_hide_foreign_owners_and_filter_scopes(postgres_factory):
    factory = postgres_factory
    first, _, _ = prepare_instance(factory, OptionModel.MODEL6)
    second, _, _ = prepare_instance(factory, OptionModel.MODEL5)
    binding = binding_for(owner="another-owner", shadow=True)
    foreign, _, _ = prepare_instance(
        factory, OptionModel.MODEL6, strategy=(binding, ScriptedAdapter(binding), basket_for())
    )
    client = db_client(factory)
    page = client.get("/api/v1/option-trials?limit=1").json()
    assert len(page["items"]) == 1 and page["next_after_id"]
    next_page = client.get(
        "/api/v1/option-trials", params={"limit": 1, "after_id": page["next_after_id"]}
    ).json()
    assert next_page["next_after_id"] is None
    assert {page["items"][0]["trial_id"], next_page["items"][0]["trial_id"]} == {
        str(first),
        str(second),
    }
    filtered = client.get("/api/v1/option-trials?model=MODEL5&index=NIFTY&shadow=true").json()
    assert [row["trial_id"] for row in filtered["items"]] == [str(second)]
    for suffix in (
        "",
        "/events",
        "/decisions",
        "/feed",
        "/status",
        "/report/measurement?from_day=2026-11-30&to_day=2026-12-01",
        "/report",
        "/report/period?from_day=2026-11-30&to_day=2026-12-01",
        "/report/expiry",
        "/audit.csv?day=2026-11-30",
        f"/commands/{uuid4()}",
    ):
        assert client.get(f"/api/v1/option-trials/{foreign}{suffix}").status_code == 404
    rejected = client.post(
        f"/api/v1/option-trials/{foreign}/commands",
        headers=HEADERS,
        json={"action": "PAUSE", "expected_revision": 1, "reason": "Pause"},
    )
    assert rejected.status_code == 404


def test_command_queue_retry_revision_and_readback(postgres_factory):
    factory = postgres_factory
    trial_id, _, _ = prepare_instance(factory, OptionModel.MODEL6)
    client = db_client(factory)
    path = f"/api/v1/option-trials/{trial_id}"
    view = client.get(path).json()
    assert view["execution_status"] == "WAITING" and view["trial"]["fixture_only"]
    body = {"action": "PAUSE", "expected_revision": view["trial"]["revision"], "reason": "Pause"}
    receipt = client.post(path + "/commands", json=body, headers=HEADERS)
    assert receipt.status_code == 202 and receipt.json()["filled"] is False
    assert client.post(path + "/commands", json=body, headers=HEADERS).json() == receipt.json()
    assert (
        client.get(path + "/commands/" + receipt.json()["command_id"]).json()["status"] == "PENDING"
    )
    changed = client.post(path + "/commands", json={**body, "reason": "Changed"}, headers=HEADERS)
    assert changed.status_code == 409
    stale = client.post(
        path + "/commands",
        json={**body, "expected_revision": 0},
        headers={**HEADERS, "Idempotency-Key": "stale-command"},
    )
    assert stale.status_code == 409
    assert (
        client.post(
            path + "/commands", json={**body, "action": "FLATTEN"}, headers=HEADERS
        ).status_code
        == 409
    )


def test_flatten_http_queue_and_saved_operator_status(postgres_factory, monkeypatch):
    factory = postgres_factory
    trial_id, _, _, _, _ = put_position(factory, False, await_expiry=False)
    # The controlled paper session runs ahead of wall time. Keep the API's
    # server-selected request time causal without accepting a client clock.
    monkeypatch.setattr(
        option_trials,
        "queue_paper_flatten",
        lambda session, sid, command: queue_paper_flatten(
            session, sid, command, now=NOW + timedelta(seconds=2)
        ),
    )
    client = db_client(factory)
    path = f"/api/v1/option-trials/{trial_id}"
    with factory() as session:
        revision = session.get_one(LiveTrialSession, trial_id).revision
    body = {"action": "FLATTEN", "expected_revision": revision, "reason": "Manual close"}
    response = client.post(path + "/commands", json=body, headers=HEADERS)
    assert response.status_code == 202
    receipt = response.json()
    assert receipt["status"] == "ACCEPTED" and not receipt["filled"]
    assert client.post(path + "/commands", json=body, headers=HEADERS).json() == receipt
    assert (
        client.post(
            path + "/commands", json={**body, "action": "PAUSE"}, headers=HEADERS
        ).status_code
        == 409
    )
    view = client.get(path).json()
    assert (
        view["execution_status"] == "OPEN"
        and view["pending_flatten_command_id"] == receipt["command_id"]
    )
    assert client.get(path + "/commands/" + receipt["command_id"]).json()["status"] == "ACCEPTED"
    events = client.get(path + "/events?limit=1").json()
    sequences = []
    while events["items"]:
        sequences.extend(row["sequence"] for row in events["items"])
        if events["next_after_sequence"] is None:
            break
        events = client.get(
            path + "/events", params={"limit": 1, "after_sequence": events["next_after_sequence"]}
        ).json()
    assert len(sequences) == len(set(sequences)) and sequences == sorted(sequences)
    page = client.get(path + "/decisions?limit=1").json()
    sources = []
    while page["items"]:
        sources.extend((row["source_sequence"], row["ordinal"]) for row in page["items"])
        if page["next_cursor"] is None:
            break
        page = client.get(path + "/decisions", params={"limit": 1, **page["next_cursor"]}).json()
    assert sources and len(sources) == len(set(sources)) and sources == sorted(sources)
