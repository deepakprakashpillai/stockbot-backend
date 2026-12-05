from datetime import timedelta

import pytest

from app.domain.live.events import InputKind
from app.infrastructure.live.option_runtime import OptionRuntime
from tests.live.test_model6_paper import NOW
from tests.live.test_model6_runtime_postgres import put_position
from tests.live.test_option_api_postgres import db_client
from tests.live.test_option_execution_postgres import input_at
from tests.live.test_option_settlement_postgres import install_settlement


@pytest.mark.parametrize("hedge", [False, True])
def test_owned_account_assessment_and_scoped_committed_measurement(postgres_factory, hedge):
    factory = postgres_factory
    trial_id, _, lease, market, basket = put_position(factory, hedge, await_expiry=False)
    install_settlement(factory)
    event = input_at(
        factory,
        lease,
        NOW + timedelta(seconds=3),
        kind=InputKind.QUOTE_PATCH,
        key=basket.legs[0].key,
        payload={
            "fields": {"bid_price": "10", "ask_price": "12", "bid_units": 75, "ask_units": 75}
        },
    )
    OptionRuntime(factory, lease, market=market).evaluate(event)
    client = db_client(factory)
    response = client.post(
        "/api/v1/option-trials/reports/assessment",
        json={"trial_ids": [str(trial_id)]},
        headers={"Origin": "http://localhost:5173"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["assessment"]["filled_entries"] == 1
    assert not response.json()["assessment"]["counted_trial"]
    result = client.get(
        f"/api/v1/option-trials/{trial_id}/report/measurement?from_day=2026-11-30&to_day=2026-11-30"
    )
    assert result.status_code == 200, result.text
    measurement = result.json()["measurement"]
    assert basket.legs[0].key in measurement["scoped_keys"]
    assert not measurement["execution_qualification_evaluated"]
