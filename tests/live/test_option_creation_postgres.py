"""Draft/version HTTP atomicity on disposable PostgreSQL, never a live trial."""

import asyncio
from dataclasses import replace
from datetime import datetime, time, timedelta
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy import func, select, text

from app.db.models.live import LivePolicy, LivePolicyInstrument, LiveTrialCommand, LiveTrialSession
from app.domain.live.policies import PolicyKind
from app.domain.live.values import canonical_hash
from app.domain.model2.market import EXCHANGE_ZONE
from app.infrastructure.live.option_preparation import collect_option_preparation
from app.infrastructure.live.option_preparation_store import save_option_preparation
from app.infrastructure.live.option_runtime import OptionRuntime
from tests.live.test_option_api_postgres import db_client
from tests.live.test_option_preparation import Broker
from tests.live.test_option_strategy_postgres import journal_event, prepare_lease

HEADERS = {"Origin": "http://localhost:5173", "Idempotency-Key": "version-once"}


def install_receipts(factory):
    # This HTTP test fixture needs the receipt table absent from Base.metadata.
    # Migration/trigger acceptance belongs to the normal migration verifier.
    with factory.begin() as session:
        session.execute(
            text("""CREATE TABLE live_creation_receipts (
          principal text NOT NULL,scope text NOT NULL,idempotency_key text NOT NULL,
          request_hash text NOT NULL,response jsonb NOT NULL,
          PRIMARY KEY(principal,scope,idempotency_key))""")
        )


def make_version(client, shadow=False):
    body = {
        "name": "Controlled HTTP draft version",
        "parameters": {
            "model": "MODEL6",
            "index": "NIFTY",
            "configuration": "6A",
            "shadow": shadow,
        },
    }
    response = client.post("/api/v1/option-trials/versions", json=body, headers=HEADERS)
    assert response.status_code == 201, response.text
    return body, response.json()


def test_versions_have_durable_retries_and_owner_scoped_readback(postgres_factory):
    factory = postgres_factory
    install_receipts(factory)
    client = db_client(factory)
    body, version = make_version(client)
    assert (
        client.post("/api/v1/option-trials/versions", json=body, headers=HEADERS).json() == version
    )
    assert client.get("/api/v1/option-trials/versions/" + version["id"]).json() == version
    response = client.post(
        "/api/v1/option-trials/versions", json={**body, "name": "Changed"}, headers=HEADERS
    )
    assert response.status_code == 409
    client.app.state.realtime_ticket_store.sessions["option-test"] = "another-owner"
    assert client.get("/api/v1/option-trials/versions/" + version["id"]).status_code == 404
    with factory() as session:
        assert (
            session.scalar(
                text(
                    "SELECT count(*) FROM algorithm_versions WHERE algorithm_key='option_paper_model6'"
                )
            )
            == 1
        )
        assert (
            session.scalar(text("SELECT active FROM algorithms WHERE key='option_paper_model6'"))
            is False
        )


class EverySessionBroker(Broker):
    """Controlled provider whose every date is a normal session, so no weekday is special."""

    async def market_timings(self, day):
        opened = datetime.combine(day, time(9, 15), EXCHANGE_ZONE)
        closed = datetime.combine(day, time(15, 30), EXCHANGE_ZONE)
        return [
            {
                "exchange": self.segment,
                "start_time": int(opened.timestamp() * 1000),
                "end_time": int(closed.timestamp() * 1000),
            }
        ]


def dated_collection(monkeypatch, session_day, expiry):
    """Controlled preparation whose weekly expiry is relative to the database clock.

    Fixed calendar dates would silently age out; the weekly and monthly listings
    below follow the supplied dates so the calendar stays internally consistent.
    """
    monkeypatch.setattr("app.infrastructure.live.option_preparation.asyncio.sleep", AsyncMock())
    market = EverySessionBroker()
    dates = {"2026-12-01": expiry, "2026-12-29": expiry + timedelta(days=28)}
    for row in market.rows:
        row["expiry"] = dates[row["expiry"]].isoformat()
    clock = datetime.combine(session_day, time(8), EXCHANGE_ZONE)
    return asyncio.run(
        collect_option_preparation(
            market, market.profile(), session_date=session_day, clock=lambda: clock
        )
    )


def draft_inputs(factory, monkeypatch, shadow, *, current_day=False):
    """Owned version, saved preparation and four approved policies; no draft is posted."""
    install_receipts(factory)
    client = db_client(factory)
    _, version = make_version(client, shadow)
    with factory.begin() as session:
        now = session.scalar(select(func.clock_timestamp()))
        today = now.astimezone(EXCHANGE_ZONE).date()
        # Weekly expiry is tomorrow; a non-current preparation was made yesterday.
        expiry = today + timedelta(days=1)
        collected = dated_collection(
            monkeypatch, today if current_day else today - timedelta(days=1), expiry
        )
        if current_day:
            day = today
            collected = replace(
                collected,
                session_date=day,
                instruments=tuple(
                    replace(row, session_date=day, fetched_at=now - timedelta(seconds=1))
                    for row in collected.instruments
                ),
            )
        prep = save_option_preparation(
            session,
            replace(collected, fetched_at=now - timedelta(seconds=1)),
            owner="test-owner",
            subscription_cap=32,
        )
        ids = sorted(prep.body["instrument_snapshot_ids"])
        bodies = {
            PolicyKind.FEATURE: {"strategy_policy_hash": version["identity"]["policy_hash"]},
            PolicyKind.CALENDAR: prep.body["calendar"],
            PolicyKind.INSTRUMENT_MANIFEST: {"instrument_snapshot_ids": ids},
            PolicyKind.PAPER: {"version": "stockbot.option-paper.v1", "max_quote_age_ms": 30000},
        }
        policies = {}
        for kind, value in bodies.items():
            row = LivePolicy(
                kind=kind.value,
                version="controlled-sql-policy",
                body=value,
                body_hash=canonical_hash(value),
                fixture_only=False,
                approval_identity="Controlled SQL fixture, not production approval",
                approval_source="test only",
                approval_at=now - timedelta(seconds=1),
            )
            session.add(row)
            policies[kind] = row
        session.flush()
        for identity in ids:
            session.add(
                LivePolicyInstrument(
                    policy_id=policies[PolicyKind.INSTRUMENT_MANIFEST].id,
                    instrument_snapshot_id=UUID(identity),
                )
            )
        body = {
            "algorithm_version_id": version["id"],
            "preparation_id": str(prep.id),
            "expiry": expiry.isoformat(),
            "starting_capital": "500000",
            "feature_policy_id": str(policies[PolicyKind.FEATURE].id),
            "calendar_policy_id": str(policies[PolicyKind.CALENDAR].id),
            "instrument_manifest_id": str(policies[PolicyKind.INSTRUMENT_MANIFEST].id),
            "paper_policy_id": str(policies[PolicyKind.PAPER].id),
        }
    return client, body, version


def draft_case(factory, monkeypatch, shadow, *, current_day=False):
    client, body, version = draft_inputs(factory, monkeypatch, shadow, current_day=current_day)
    headers = {**HEADERS, "Idempotency-Key": "draft-once"}
    response = client.post("/api/v1/option-trials", json=body, headers=headers)
    assert response.status_code == 201, response.text
    receipt = response.json()
    return client, body, receipt, version


@pytest.mark.parametrize("shadow", [False, True])
def test_draft_is_atomic_retryable_pinned_and_rejects_fixture_capture(
    postgres_factory, monkeypatch, shadow
):
    factory = postgres_factory
    client, body, receipt, version = draft_case(factory, monkeypatch, shadow)
    headers = {**HEADERS, "Idempotency-Key": "draft-once"}
    assert not receipt["started"] and receipt["state"] == "CREATED" and not receipt["fixture_only"]
    assert client.post("/api/v1/option-trials", json=body, headers=headers).json() == receipt
    assert (
        client.post(
            "/api/v1/option-trials",
            json=body,
            headers={**headers, "Idempotency-Key": "duplicate-cycle"},
        ).status_code
        == 409
    )
    trial_id = UUID(receipt["trial_id"])
    view = client.get(f"/api/v1/option-trials/{trial_id}")
    assert view.status_code == 200, view.text
    assert view.json()["binding"]["parameter_version_id"] == version["id"]
    with factory() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        assert trial.current_stream_id is None and trial.cursor == 0
        assert trial.mode == ("SHADOW" if shadow else "PAPER")
        assert (trial.starting_capital is None) == shadow
        assert session.scalar(select(func.count()).select_from(LiveTrialSession)) == 1
    # A controlled journal barrier confirms the unchanged real-binding guard;
    # this is not provider data or successful capture-time admission.
    from app.db.repositories.live import accept_command

    lease = prepare_lease(factory)
    with factory.begin() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        command_id = accept_command(
            session,
            session_id=trial_id,
            principal="test-owner",
            idempotency_key="controlled-start",
            command="START",
            expected_revision=trial.revision,
            request_body={},
        ).id
    OptionRuntime(factory, lease).evaluate(journal_event(factory, lease, command_id=command_id))
    with factory() as session:
        assert session.get_one(LiveTrialSession, trial_id).state == "CREATED"
        assert session.get_one(LiveTrialCommand, command_id).status == "REJECTED"


def test_preflight_discovers_exactly_the_policies_draft_creation_accepted(
    postgres_factory, monkeypatch
):
    factory = postgres_factory
    # Discovery is independent of whether the fixture expiry is still in the future.
    client, body, _ = draft_inputs(factory, monkeypatch, False)
    with factory.begin() as session:
        now = session.scalar(select(func.clock_timestamp()))
        decoys = (
            # Pins other strategy rules.
            (PolicyKind.FEATURE, {"strategy_policy_hash": "f" * 64}, False, now),
            # Approval is in the future.
            (
                PolicyKind.PAPER,
                {"version": "later", "max_quote_age_ms": 30000},
                False,
                now + timedelta(hours=1),
            ),
            # Different quote-age rule from the frozen specification.
            (PolicyKind.PAPER, {"version": "other", "max_quote_age_ms": 5000}, False, now),
        )
        for kind, value, fixture, approved in decoys:
            session.add(
                LivePolicy(
                    kind=kind.value,
                    version="controlled-decoy",
                    body=value,
                    body_hash=canonical_hash(value),
                    fixture_only=fixture,
                    approval_identity="Controlled SQL fixture, not production approval",
                    approval_source="test only",
                    approval_at=approved,
                )
            )
    preflight = {
        "preparation_id": body["preparation_id"],
        "model": "MODEL6",
        "configuration": "6A",
        "expiry": body["expiry"],
    }
    response = client.post(
        "/api/v1/option-trials/preflight", json=preflight, headers={"Origin": HEADERS["Origin"]}
    )
    assert response.status_code == 200, response.text
    candidates = response.json()["policy_candidates"]
    assert candidates["selection"] == {
        "feature_policy_id": body["feature_policy_id"],
        "calendar_policy_id": body["calendar_policy_id"],
        "instrument_manifest_id": body["instrument_manifest_id"],
        "paper_policy_id": body["paper_policy_id"],
    }
    assert [row["id"] for row in candidates["paper"]] == [body["paper_policy_id"]]
    readiness = response.json()["readiness"]
    assert not any(code.startswith("NO_APPROVED_") for code in readiness["blocking"])
    assert response.json()["can_start"] is False
