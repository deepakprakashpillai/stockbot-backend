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


def test_decisions_provenance_and_candles_read_committed_journal(postgres_factory, monkeypatch):
    from app.infrastructure.live import option_candles

    trial_id, *_ = put_position(postgres_factory, False, await_expiry=False)
    client = db_client(postgres_factory)
    path = f"/api/v1/option-trials/{trial_id}"
    status = client.get(path + "/status").json()
    assert status["detail"]["trial"]["provenance"] == "SYNTHETIC"
    decisions = client.get(path + "/decisions?limit=200").json()["items"]
    assert decisions and all(row["available_at"] for row in decisions)
    latest = max(decisions, key=lambda row: (row["source_sequence"], row["ordinal"]))
    assert latest["available_at"] == status["latest_decision"]["available_at"]
    # The controlled fixture has no market preparation, so no series is bound.
    response = client.get(
        path + "/candles", params={"from_day": "2026-11-01", "to_day": "2026-11-30"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["instrument_key"] is None and response.json()["items"] == []
    # Bind the fixture spot key to exercise the real committed-journal query; the
    # fixture bar carries only a close, so it is reported as incomplete, not invented.
    monkeypatch.setattr(option_candles, "series_key", lambda *args: "FIXTURE|SPOT")
    day = status["detail"]["checkpoint_at"][:10]
    result = client.get(path + "/candles", params={"from_day": day, "to_day": day}).json()
    assert result["provenance"] == "SYNTHETIC" and result["items"] == []
    assert result["incomplete_bars_skipped"] == 1
    too_long = client.get(
        path + "/candles", params={"from_day": "2026-10-01", "to_day": "2026-12-01"}
    )
    assert too_long.status_code == 422
