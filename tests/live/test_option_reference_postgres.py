"""Disposable database checks for immutable imports, refresh and journal opening inputs."""

import asyncio
from dataclasses import replace
from datetime import datetime, time, timedelta
from unittest.mock import AsyncMock

import pytest

from app.db.models.live import LiveTrialSession
from app.db.models.option_market import OptionMarketPreparation
from app.db.models.option_strategy import OptionStrategyInstance
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.option_strategy import OptionIndex, OptionModel
from app.domain.model2.market import EXCHANGE_ZONE
from app.infrastructure.live.option_market_runtime import OptionMarketRuntime
from app.infrastructure.live.option_preparation import collect_option_preparation
from app.infrastructure.live.option_preparation_store import (
    attach_official_history,
    preparation_summary,
    save_option_preparation,
)
from tests.live.test_expiry_condors import setup as condor_setup
from tests.live.test_option_execution_postgres import input_at
from tests.live.test_option_preparation import Broker
from tests.live.test_option_reference_import import DAY, IMPORTED, source_manifest
from tests.live.test_option_strategy import basket_for
from tests.live.test_option_strategy_postgres import prepare_instance, prepare_lease


def collected(monkeypatch, index=OptionIndex.NIFTY):
    monkeypatch.setattr("app.infrastructure.live.option_preparation.asyncio.sleep", AsyncMock())
    broker = Broker(index)
    stamp = datetime.combine(DAY, time(8), EXCHANGE_ZONE)
    return asyncio.run(
        collect_option_preparation(broker, broker.profile(), session_date=DAY, clock=lambda: stamp)
    )


def test_history_import_is_a_new_causal_revision_and_survives_refresh(
    postgres_factory, monkeypatch
):
    factory = postgres_factory
    source = collected(monkeypatch)
    manifest, files = source_manifest()
    with factory.begin() as session:
        original = save_option_preparation(session, source, owner="test-owner", subscription_cap=32)
        original_id, original_hash = original.id, original.body_hash
        imported = attach_official_history(
            session,
            original_id,
            owner="test-owner",
            manifest=manifest,
            files=files,
            imported_at=IMPORTED,
        )
        imported_id = imported.id
        assert imported_id != original_id
        assert (
            save_option_preparation(session, source, owner="test-owner", subscription_cap=32).id
            == imported_id
        )
        assert (
            attach_official_history(
                session,
                original_id,
                owner="test-owner",
                manifest=manifest,
                files=files,
                imported_at=IMPORTED + timedelta(seconds=1),
            ).id
            == imported_id
        )
        refreshed = save_option_preparation(
            session,
            replace(source, fetched_at=IMPORTED + timedelta(minutes=30)),
            owner="test-owner",
            subscription_cap=32,
        )
        refreshed_id = refreshed.id
        assert refreshed.body["daily_close_history"] == imported.body["daily_close_history"]
        assert preparation_summary(refreshed)["official_close_history_imported"]
    trial_id, _, _ = prepare_instance(factory, OptionModel.MODEL6, preparation_id=original_id)
    lease = prepare_lease(factory)
    runtime = OptionMarketRuntime(factory, lease, cap=32)
    with factory() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        instance = session.get_one(OptionStrategyInstance, trial_id)
        assert (
            runtime._preparation(session, trial, instance, IMPORTED - timedelta(seconds=1)).id
            == original_id
        )
        assert (
            runtime._preparation(session, trial, instance, IMPORTED + timedelta(seconds=1)).id
            == imported_id
        )
        assert (
            runtime._preparation(session, trial, instance, IMPORTED + timedelta(hours=1)).id
            == refreshed_id
        )
        assert session.get_one(OptionMarketPreparation, original_id).body_hash == original_hash
        assert (
            "daily_close_history" not in session.get_one(OptionMarketPreparation, original_id).body
        )


def test_import_owner_mismatch_does_not_change_any_preparation(postgres_factory, monkeypatch):
    source = collected(monkeypatch)
    manifest, files = source_manifest()
    with postgres_factory.begin() as session:
        original = save_option_preparation(session, source, owner="owner-a", subscription_cap=32)
        digest = original.body_hash
        with pytest.raises(ValueError, match="owner"):
            attach_official_history(
                session,
                original.id,
                owner="owner-b",
                manifest=manifest,
                files=files,
                imported_at=IMPORTED,
            )
        assert original.body_hash == digest and "daily_close_history" not in original.body


def test_normal_market_frame_uses_imported_official_close_and_recorded_opening_bars(
    postgres_factory, monkeypatch
):
    factory = postgres_factory
    source = collected(monkeypatch)
    manifest, files = source_manifest()
    with factory.begin() as session:
        original = save_option_preparation(session, source, owner="test-owner", subscription_cap=32)
        original_id = original.id
        imported_id = attach_official_history(
            session,
            original_id,
            owner="test-owner",
            manifest=manifest,
            files=files,
            imported_at=IMPORTED,
        ).id
    binding, adapter = condor_setup(OptionModel.MODEL5, shadow=True)
    trial_id, _, _ = prepare_instance(
        factory,
        OptionModel.MODEL5,
        preparation_id=original_id,
        strategy=(binding, adapter, basket_for(OptionModel.MODEL5)),
    )
    lease = prepare_lease(factory)
    end = datetime.combine(DAY, time(9, 20), EXCHANGE_ZONE)
    for key, opened, close in (
        (source.profile.spot_key, "25400", "26000"),
        (source.profile.vix_key, "14", "18"),
    ):
        input_at(
            factory,
            lease,
            end,
            kind=InputKind.BAR_FINAL,
            key=key,
            source_at=end,
            origin=InputOrigin.REST_HISTORY,
            payload={
                "start": (end - timedelta(minutes=5)).isoformat(),
                "end": end.isoformat(),
                "open": opened,
                "close": close,
                "fidelity": "PROVIDER_COMPLETE",
            },
        )
    later = end + timedelta(minutes=5)
    cut = input_at(factory, lease, later)
    market = OptionMarketRuntime(factory, lease, cap=32)
    with factory() as session:
        observations, context = market.frame(
            session,
            session.get_one(LiveTrialSession, trial_id),
            session.get_one(OptionStrategyInstance, trial_id),
            cut,
        )
        data = context.read()
        assert data["preparation_id"] == str(imported_id)
        assert data["opening_reference_status"] == "READY"
        reference = data["opening_reference"]
        assert reference["previous_close"] == "25020"
        assert reference["opening_spot"] == "25400" and reference["opening_vix"] == "14"
        assert len(observations) == 2
