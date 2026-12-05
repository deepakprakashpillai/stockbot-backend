import csv
import io
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.api.v1 import option_trials
from app.application.live.option_reporting import open_margin_report
from tests.live.test_option_api import client_for
from tests.live.test_option_execution import NOW
from tests.live.test_option_strategy import binding_for


def setup(monkeypatch, *, count=1, large=False):
    session, trial = MagicMock(), SimpleNamespace(id=uuid4())
    binding = binding_for()
    closed = []
    monkeypatch.setattr(option_trials, "owned_trial", lambda *args, **kwargs: (trial, object()))
    monkeypatch.setattr(option_trials, "restore_option_strategy", lambda *args: (binding, None))

    def rows(*args, **kwargs):
        try:
            for _ in range(count):
                yield (
                    "decision",
                    {"event_time": NOW, "reason": "private-row" + ("x" * 3000 if large else "")},
                )
        finally:
            closed.append(True)

    monkeypatch.setattr(option_trials, "daily_rows", rows)
    # D06: the daily CSV ends with the owner-wide open-margin total (none open here).
    monkeypatch.setattr(option_trials, "read_open_margin", lambda *args: open_margin_report([]))
    return client_for(session), session, trial, closed


def test_download_is_complete_utf8_csv_with_verifiable_checksum(monkeypatch):
    client, session, trial, closed = setup(monkeypatch)
    response = client.get(f"/api/v1/option-trials/{trial.id}/audit.csv?day=2026-11-30")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/csv")
    assert response.headers["x-content-sha256"] == sha256(response.content).hexdigest()
    assert (
        response.headers["x-export-rows"] == "2" and response.headers["cache-control"] == "no-store"
    )
    assert str(trial.id) in response.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(response.text)))
    assert len(rows) == 2 and "open_margin_total" in rows[-1].values()
    assert closed == [True]
    session.commit.assert_not_called()


@pytest.mark.parametrize("cause", ["rows", "bytes"])
def test_limits_return_json_error_without_partial_csv(monkeypatch, cause):
    client, session, trial, closed = setup(monkeypatch, count=2, large=cause == "bytes")
    if cause == "bytes":
        monkeypatch.setattr("app.application.live.option_daily_export.MAX_BYTES", 512)
    response = client.get(f"/api/v1/option-trials/{trial.id}/audit.csv?day=2026-11-30&max_rows=1")
    assert response.status_code == 409 and response.headers["content-type"].startswith(
        "application/json"
    )
    assert "private-row" not in response.text and "content-disposition" not in response.headers
    assert closed == [True]
    session.commit.assert_not_called()
