"""Controlled normal-capture admission via authenticated HTTP and real SQL journals."""

from uuid import UUID

import pytest

from app.db.models.algorithms import AlgorithmVersion
from app.db.models.live import LiveRuntimeControl, LiveTrialSession
from app.domain.live.values import canonical_hash
from app.infrastructure.live.control_store import control_input
from app.infrastructure.live.input_store import PostgresInputStore
from app.infrastructure.live.model2_runtime import DECODER_DIGEST
from app.infrastructure.live.option_runtime import OptionRuntime
from app.infrastructure.live.ownership_store import PostgresOwnership
from tests.live.test_option_creation_postgres import HEADERS, draft_case
from tests.live.test_option_execution_postgres import install_ledger
from tests.live.test_option_settlement_postgres import install_settlement


def capture(factory, *, qualified=True):
    with factory.begin() as session:
        session.add(LiveRuntimeControl(id="primary", status="DISABLED"))
    ownership = PostgresOwnership(factory)
    lease = ownership.start(
        decoder_digest=DECODER_DIGEST if qualified else "0" * 64,
        config_hash=canonical_hash({"fixture_only": False}),
        metadata_hash=canonical_hash({"fixture_only": False, "per_trial_manifest": True}),
    )
    return ownership, lease


def apply_next(factory, lease):
    pending = control_input(factory, lease, fixture=False)
    assert pending is not None
    store = PostgresInputStore(
        factory, owner=lease.owner, fence=lease.fence, stream=lease.stream, epoch=lease.epoch
    )
    (cut,) = store.append((pending,))
    runtime = OptionRuntime(factory, lease)
    runtime.evaluate(cut)
    runtime.evaluate(cut)
    return cut


@pytest.mark.parametrize("shadow", [False, True])
def test_authenticated_start_admits_exact_draft_and_restores_without_a_fake_fill(
    postgres_factory, monkeypatch, shadow
):
    factory = postgres_factory
    client, _, receipt, _ = draft_case(factory, monkeypatch, shadow, current_day=True)
    install_ledger(factory)
    install_settlement(factory)
    ownership, lease = capture(factory)
    path = f"/api/v1/option-trials/{receipt['trial_id']}"
    body = {
        "action": "START",
        "expected_revision": receipt["revision"],
        "reason": "Controlled paper start",
    }
    headers = {**HEADERS, "Idempotency-Key": "start-once"}
    response = client.post(path + "/commands", json=body, headers=headers)
    assert response.status_code == 202, response.text
    command_id = response.json()["command_id"]
    cut = apply_next(factory, lease)
    result = client.get(path + "/commands/" + command_id).json()
    assert result["status"] == "APPLIED" and not result["filled"]
    assert result["result"]["admission"]["source_sequence"] == cut.sequence
    assert result["result"]["admission"]["quote_qualification"] == "DEFERRED_TO_EXECUTOR"
    view = client.get(path).json()
    assert view["trial"]["state"] == "RUNNING" and view["trial"]["sequence"] == cut.sequence
    assert view["position"] is None and not view["trial"]["counted_trial"]
    assert (
        client.post(path + "/commands", json=body, headers=headers).json()["command_id"]
        == command_id
    )
    assert (
        client.post(
            path + "/commands",
            json={**body, "expected_revision": view["trial"]["revision"]},
            headers={**headers, "Idempotency-Key": "another-start"},
        ).status_code
        == 409
    )
    report = client.get(path + "/report").json()
    assert report["reconciliation"] == "NOT_STARTED" and report["fills"] == []
    # Restart through the actual ownership/rebind path. No provider feed or
    # market performance acceptance is claimed by this controlled SQL fixture.
    ownership.finish(lease, "OPERATOR_SHUTDOWN", None)
    lease = ownership.start(
        decoder_digest=DECODER_DIGEST,
        config_hash=canonical_hash({"fixture_only": False}),
        metadata_hash=canonical_hash({"fixture_only": False, "per_trial_manifest": True}),
    )
    (timer,) = OptionRuntime(factory, lease).due()
    store = PostgresInputStore(
        factory, owner=lease.owner, fence=lease.fence, stream=lease.stream, epoch=lease.epoch
    )
    (cut,) = store.append((timer,))
    OptionRuntime(factory, lease).evaluate(cut)
    with factory() as session:
        trial = session.get_one(LiveTrialSession, UUID(receipt["trial_id"]))
        assert trial.current_stream_id == lease.stream and trial.state == "RUNNING"
        assert trial.checkpoint["execution"]["state"]["recovery"]["blocked"]


@pytest.mark.parametrize(
    "cause,code",
    [
        ("archived", "EXPANDED_DRAFT_IDENTITY_INVALID"),
        ("capture", "EXPANDED_CAPTURE_IDENTITY_INVALID"),
    ],
)
def test_worker_rechecks_evidence_after_the_http_request(
    postgres_factory, monkeypatch, cause, code
):
    factory = postgres_factory
    client, _, receipt, version = draft_case(factory, monkeypatch, False, current_day=True)
    install_ledger(factory)
    install_settlement(factory)
    _, lease = capture(factory, qualified=cause != "capture")
    path = f"/api/v1/option-trials/{receipt['trial_id']}"
    response = client.post(
        path + "/commands",
        json={"action": "START", "expected_revision": receipt["revision"], "reason": "Controlled"},
        headers={**HEADERS, "Idempotency-Key": "start-once"},
    )
    assert response.status_code == 202, response.text
    if cause == "archived":
        with factory.begin() as session:
            session.get_one(AlgorithmVersion, UUID(version["id"])).archived = True
    apply_next(factory, lease)
    result = client.get(path + "/commands/" + response.json()["command_id"]).json()
    assert result["status"] == "REJECTED" and result["result"]["reason"] == code
    assert client.get(path).json()["trial"]["state"] == "CREATED"
