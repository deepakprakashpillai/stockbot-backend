import pytest

from tests.live.test_model6_runtime_postgres import put_position
from tests.live.test_option_api_postgres import db_client


@pytest.mark.parametrize("hedge", [False, True])
def test_status_reads_latest_committed_decision_and_retains_fixture_provenance(
    postgres_factory, hedge
):
    trial_id, *_ = put_position(postgres_factory, hedge, await_expiry=False)
    client = db_client(postgres_factory)
    path = f"/api/v1/option-trials/{trial_id}"
    response = client.get(path + "/status")
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["detail"]["execution_status"] == "OPEN"
    assert result["detail"]["trial"]["fixture_only"]
    decisions = client.get(path + "/decisions?limit=200").json()["items"]
    latest = max(decisions, key=lambda row: (row["source_sequence"], row["ordinal"]))
    assert result["latest_decision"]["id"] == latest["id"]
    assert result["latest_decision"]["source_sequence"] <= result["detail"]["trial"]["sequence"]
    assert not result["feed"]["execution_qualification_evaluated"]
    assert not result["schedule"]["execution_qualification_evaluated"]
