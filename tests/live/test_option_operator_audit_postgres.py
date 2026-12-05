import csv
import io
from datetime import timedelta

import pytest

from app.application.live.option_daily_export import write_daily_audit
from app.cli.export_option_day import daily_rows
from app.infrastructure.live.option_market_runtime import OptionMarketRuntime
from app.infrastructure.live.option_preparation_store import save_option_preparation
from tests.live.test_model6_paper import NOW
from tests.live.test_model6_runtime_postgres import put_position
from tests.live.test_option_operator_postgres import queue
from tests.live.test_option_preparation_postgres import collection
from tests.live.test_option_settlement_postgres import install_settlement


def test_daily_csv_reads_committed_operator_and_execution_journals(postgres_factory):
    factory = postgres_factory
    trial_id, binding, _, _, _ = put_position(factory, False, await_expiry=False)
    install_settlement(factory)
    queue(factory, trial_id)
    output = io.StringIO()
    with factory() as session:
        rows = daily_rows(session, trial_id, NOW.date(), max_rows=1000)
        write_daily_audit(
            output,
            rows,
            scope={
                "trial_id": str(trial_id),
                "fixture_only": True,
                **binding.scope.model_dump(mode="json"),
            },
            max_rows=1000,
        )
    kinds = {row["record_type"] for row in csv.DictReader(io.StringIO(output.getvalue()))}
    assert {"operator_or_alert", "decision", "fill", "ledger"} <= kinds


@pytest.mark.parametrize("blocked", [False, True])
def test_exit_subscriptions_survive_stale_or_blocked_preparation(
    postgres_factory, monkeypatch, blocked
):
    factory = postgres_factory
    prepared = collection(monkeypatch)
    with factory.begin() as session:
        preparation_id = save_option_preparation(
            session, prepared, owner="test-owner", subscription_cap=2 if blocked else 32
        ).id
    _, _, lease, _, basket = put_position(
        factory, False, await_expiry=False, preparation_id=preparation_id
    )
    market = OptionMarketRuntime(factory, lease, cap=4)
    targets = market.subscriptions(now=NOW + timedelta(days=1, hours=-5))
    assert len(targets) == 1
    assert {leg.key for leg in basket.legs} <= set(targets[0].keys)
    assert len(targets[0].keys) == 4 and targets[0].held
