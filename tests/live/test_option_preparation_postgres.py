"""Preparation persistence and restart-safe scheduled inputs on PostgreSQL."""

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

from sqlalchemy import select

from app.db.models.live import LiveTrialSession
from app.db.models.option_strategy import OptionStrategyInstance
from app.domain.live.option_strategy import OptionModel
from app.domain.model2.market import EXCHANGE_ZONE
from app.infrastructure.live.input_store import PostgresInputStore
from app.infrastructure.live.option_market_runtime import OptionMarketRuntime
from app.infrastructure.live.option_preparation import collect_option_preparation
from app.infrastructure.live.option_preparation_store import (
    list_option_preparations,
    preparation_summary,
    save_option_preparation,
)
from app.infrastructure.live.option_runtime import OptionRuntime
from tests.live.test_option_preparation import DAY, NOW, Broker
from tests.live.test_option_strategy_postgres import prepare_instance, prepare_lease, start_instance


def collection(monkeypatch):
    monkeypatch.setattr("app.infrastructure.live.option_preparation.asyncio.sleep", AsyncMock())
    market = Broker()
    return asyncio.run(
        collect_option_preparation(market, market.profile(), session_date=DAY, clock=lambda: NOW)
    )


def test_preparations_are_idempotent_scoped_and_report_capacity(postgres_factory, monkeypatch):
    prepared = collection(monkeypatch)
    with postgres_factory.begin() as session:
        first = save_option_preparation(session, prepared, owner="first-owner", subscription_cap=2)
        first_id = first.id
        assert (
            save_option_preparation(session, prepared, owner="first-owner", subscription_cap=2).id
            == first_id
        )
        summary = preparation_summary(first)
        assert summary["data_prepared"] is False
        assert summary["blockers"] == ["SUBSCRIPTION_CAPACITY_EXCEEDED"]
        assert summary["strategy_activation"] is False
        second = save_option_preparation(
            session, prepared, owner="second-owner", subscription_cap=32
        )
        assert second.id != first_id
    with postgres_factory() as session:
        assert [
            row["id"] for row in list_option_preparations(session, owner="first-owner", day=DAY)
        ] == [str(first_id)]
        assert list_option_preparations(session, owner="missing-owner", day=DAY) == []


def test_scheduled_timer_is_durable_and_context_is_from_its_preparation(
    postgres_factory, monkeypatch
):
    prepared = collection(monkeypatch)
    with postgres_factory.begin() as session:
        prep_id = save_option_preparation(
            session, prepared, owner="test-owner", subscription_cap=32
        ).id
    trial_id, binding, adapter = prepare_instance(
        postgres_factory, OptionModel.MODEL6, preparation_id=prep_id
    )
    lease = prepare_lease(postgres_factory)
    market = OptionMarketRuntime(postgres_factory, lease, cap=32)
    runtime = OptionRuntime(
        postgres_factory, lease, adapters={binding.adapter_identity: adapter}, market=market
    )
    start_instance(postgres_factory, lease, runtime, trial_id)
    now = datetime(2026, 11, 30, 15, 20, tzinfo=EXCHANGE_ZONE)
    timers = market.due(now=now)
    assert len(timers) == 1
    journal = PostgresInputStore(
        postgres_factory,
        owner=lease.owner,
        fence=lease.fence,
        stream=lease.stream,
        epoch=lease.epoch,
    )
    cut = journal.append(timers)[0]
    assert market.due(now=now + timedelta(seconds=1)) == ()
    restarted = OptionMarketRuntime(postgres_factory, lease, cap=32)
    assert restarted.due(now=now + timedelta(seconds=2)) == ()
    with postgres_factory() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        instance = session.get_one(OptionStrategyInstance, trial_id)
        observations, state = restarted.frame(session, trial, instance, cut)
        assert observations == ()
        assert state.read()["preparation_id"] == str(prep_id)
        assert state.read()["current"] is True
        assert (
            session.scalar(select(LiveTrialSession.id).where(LiveTrialSession.id == trial_id))
            == trial_id
        )
