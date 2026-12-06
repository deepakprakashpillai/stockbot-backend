"""The morning approval command yields policies that preflight selects and a draft accepts."""

from dataclasses import replace
from datetime import timedelta

from sqlalchemy import func, select

from app.cli.approve_option_policies import approve, current_adapters
from app.db.models.live import LivePolicy
from app.domain.live.option_strategy import OptionIndex
from app.domain.model2.market import EXCHANGE_ZONE
from app.infrastructure.live.option_preparation_store import save_option_preparation
from tests.live.test_option_api_postgres import db_client
from tests.live.test_option_creation_postgres import (
    HEADERS,
    dated_collection,
    install_receipts,
    make_version,
)


def test_approval_command_feeds_preflight_and_draft(postgres_factory, monkeypatch):
    factory = postgres_factory
    install_receipts(factory)
    client = db_client(factory)
    _, version = make_version(client)
    with factory.begin() as session:
        now = session.scalar(select(func.clock_timestamp()))
        today = now.astimezone(EXCHANGE_ZONE).date()
        expiry = today + timedelta(days=1)
        collected = dated_collection(monkeypatch, today, expiry)
        collected = replace(
            collected,
            fetched_at=now - timedelta(seconds=2),
            instruments=tuple(
                replace(row, session_date=today, fetched_at=now - timedelta(seconds=2))
                for row in collected.instruments
            ),
        )
        prep = save_option_preparation(session, collected, owner="test-owner", subscription_cap=32)
        first = approve(
            session,
            preparation=prep,
            identity="Test approver (owner approval, paper only)",
            source="test",
            now=now - timedelta(seconds=1),
        )
        assert all(row["created"] for row in first["feature"])
        assert len(first["feature"]) == len(current_adapters(OptionIndex.NIFTY))
        # Running it again the same day reuses every approval instead of duplicating it.
        again = approve(session, preparation=prep, identity="Someone else", source="test", now=now)
        assert not any(row["created"] for row in again["feature"])
        assert not again["calendar"]["created"] and not again["paper"]["created"]
        assert not again["instrument_manifest"]["created"]
        prep_id = str(prep.id)
        policy_rows = session.scalar(select(func.count()).select_from(LivePolicy))
        assert policy_rows == len(first["feature"]) + 3

    preflight = {
        "preparation_id": prep_id,
        "model": "MODEL6",
        "configuration": "6A",
        "expiry": expiry.isoformat(),
    }
    response = client.post(
        "/api/v1/option-trials/preflight", json=preflight, headers={"Origin": HEADERS["Origin"]}
    )
    assert response.status_code == 200, response.text
    selection = response.json()["policy_candidates"]["selection"]
    model6 = next(row for row in first["feature"] if row["model"] == "MODEL6")
    assert selection == {
        "feature_policy_id": model6["id"],
        "calendar_policy_id": first["calendar"]["id"],
        "instrument_manifest_id": first["instrument_manifest"]["id"],
        "paper_policy_id": first["paper"]["id"],
    }
    draft = {
        "algorithm_version_id": version["id"],
        "preparation_id": prep_id,
        "expiry": expiry.isoformat(),
        "starting_capital": "500000",
        **selection,
    }
    created = client.post(
        "/api/v1/option-trials",
        json=draft,
        headers={**HEADERS, "Idempotency-Key": "approved-draft"},
    )
    assert created.status_code == 201, created.text
    assert created.json()["state"] == "CREATED" and not created.json()["fixture_only"]
