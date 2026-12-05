from uuid import uuid4

import pytest

from app.domain.live.option_strategy import OptionModel
from tests.live.test_option_api_postgres import db_client
from tests.live.test_option_execution_postgres import install_ledger
from tests.live.test_option_settlement_postgres import install_settlement
from tests.live.test_option_strategy_postgres import prepare_instance


@pytest.mark.parametrize("missing", [False, True])
def test_comparison_reconciles_owned_drafts_and_rejects_missing_member(postgres_factory, missing):
    factory = postgres_factory
    install_ledger(factory)
    install_settlement(factory)
    first, *_ = prepare_instance(factory, OptionModel.MODEL6, execution=True)
    second, *_ = prepare_instance(factory, OptionModel.MONTHLY_HEDGE, execution=True)
    client = db_client(factory)
    response = client.post(
        "/api/v1/option-trials/reports/compare",
        headers={"Origin": "http://localhost:5173"},
        json={
            "trial_ids": [str(first), str(uuid4() if missing else second)],
            "from_day": "2026-11-30",
            "to_day": "2026-12-01",
        },
    )
    if missing:
        assert response.status_code == 404
    else:
        assert response.status_code == 200, response.text
        result = response.json()
        assert len(result["items"]) == 2
        assert all(not row["account_initialized"] for row in result["items"])
        assert result["fixture_only"] and not result["counted_trial"]
        assert result["selected_primary_hedge_count"] == 0
        assert not result["primary_open_exposure"]
