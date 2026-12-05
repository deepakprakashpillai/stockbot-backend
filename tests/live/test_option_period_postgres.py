"""Reconciled period reports and complete CSV against disposable PostgreSQL."""

import csv
import io
from datetime import timedelta
from decimal import Decimal

import pytest

from app.domain.live.option_execution import terminal_cash_flow
from app.domain.live.option_settlement import settlement_times
from app.domain.model2.market import EXCHANGE_ZONE
from app.infrastructure.live.option_runtime import OptionRuntime
from app.infrastructure.live.option_settlement_store import save_publication
from tests.live.test_model6_paper import frame
from tests.live.test_model6_runtime_postgres import put_position
from tests.live.test_option_api_postgres import db_client
from tests.live.test_option_execution_postgres import input_at
from tests.live.test_option_settlement import evidence
from tests.live.test_option_settlement_postgres import install_settlement


@pytest.mark.parametrize("hedge", [False, True])
def test_held_period_reports_cash_without_realization(postgres_factory, hedge):
    trial_id, binding, *_ = put_position(postgres_factory, hedge, await_expiry=False)
    install_settlement(postgres_factory)
    client = db_client(postgres_factory)
    path = f"/api/v1/option-trials/{trial_id}/report"
    response = client.get(path + "/period?from_day=2026-11-30&to_day=2026-11-30")
    assert response.status_code == 200, response.text
    result = response.json()
    assert Decimal(result["totals"]["cash_flow"]) == (-900 if hedge else 750)
    assert Decimal(result["totals"]["realized_net"]) == 0
    assert not result["closed_trades"]
    assert result["current_position_status"] == "OPEN"
    expiry = client.get(path + "/expiry").json()
    assert expiry["to_day"] == binding.scope.expiry.isoformat()


@pytest.mark.parametrize("hedge", [False, True])
def test_official_application_period_and_csv_retain_settlement_evidence(postgres_factory, hedge):
    factory = postgres_factory
    trial_id, binding, lease, market, basket = put_position(factory, hedge)
    install_settlement(factory)
    close, _ = settlement_times(frame().calendar, binding.scope.expiry)
    at = close + timedelta(days=1, minutes=20)
    proof = evidence(
        "24000", expiry=binding.scope.expiry, published_at=at, verified_at=at, available_at=at
    )
    with factory.begin() as session:
        save_publication(session, proof)
    OptionRuntime(factory, lease, market=market).evaluate(
        input_at(factory, lease, at + timedelta(seconds=1))
    )
    client = db_client(factory)
    day = at.astimezone(EXCHANGE_ZONE).date().isoformat()
    path = f"/api/v1/option-trials/{trial_id}"
    response = client.get(path + f"/report/period?from_day={day}&to_day={day}")
    assert response.status_code == 200, response.text
    result = response.json()
    cash = terminal_cash_flow(basket, proof.price) - 200
    assert Decimal(result["totals"]["cash_flow"]) == cash
    assert Decimal(result["totals"]["realized_net"]) == cash + (-900 if hedge else 750)
    assert result["totals"]["official_settlement_count"] == 1
    assert result["totals"]["quote_closed_count"] == 0
    assert result["closed_trades"][0]["official_evidence"]["source_sha256"] == proof.source_sha256
    download = client.get(path + f"/audit.csv?day={day}")
    assert download.status_code == 200, download.text
    kinds = {row["record_type"] for row in csv.DictReader(io.StringIO(download.text))}
    assert {"settlement", "ledger"} <= kinds and "fill" not in kinds
    limited = client.get(path + f"/audit.csv?day={day}&max_rows=1")
    assert limited.status_code == 409 and "application/json" in limited.headers["content-type"]
