"""Readable reason catalogue and committed-candle history for saved expanded sessions."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.api.option_catalogue import catalogue
from app.infrastructure.live import option_candles
from tests.live.test_option_api import client_for


def test_catalogue_is_unique_and_lists_every_answered_partner_decision():
    result = catalogue()
    codes = [row.code for row in result.reasons]
    assert len(codes) == len(set(codes))
    assert [row.id for row in result.pending_decisions] == [
        "D01",
        "D02",
        "D03",
        "D04",
        "D05",
        "D06",
    ]
    assert {row.status for row in result.pending_decisions} == {"RESOLVED"}
    assert {str(row.resolved_on) for row in result.pending_decisions} == {"2026-12-05"}
    # Superseded blockers stay readable for replayed older sessions.
    assert {f"{row.id}_UNRESOLVED" for row in result.pending_decisions} <= set(codes)
    partner_codes = {
        "STRIKE_SUB",
        "SKIP_STRIKE",
        "STOP_SHADOW_BIDASK",
        "OVERLAP_M2",
        "R_DEFAULT",
        "VIX_GAP",
        "SKIP_MARGIN",
        "MAXLOSS_OVER",
        "WOULD_PAUSE_DAILY",
        "WOULD_PAUSE_MONTHLY",
        "WOULD_PAUSE_STREAK",
        "SCALED_REAL_FEED_ADMISSION_PENDING_ACCESS_AND_DATA",
    }
    assert partner_codes <= set(codes)


def test_catalogue_covers_preflight_deferred_and_policy_codes():
    from app.api.option_setups import DEFERRED_TO_START
    from app.domain.live.policies import PolicyKind

    codes = {row.code for row in catalogue().reasons}
    assert set(DEFERRED_TO_START) <= codes
    assert {f"NO_APPROVED_{kind.value}_POLICY" for kind in PolicyKind} <= codes


def test_catalogue_requires_authentication():
    assert client_for(authenticated=False).get("/api/v1/option-trials/catalogue").status_code == 401
    response = client_for().get("/api/v1/option-trials/catalogue")
    assert response.status_code == 200
    assert response.json()["version"] == "stockbot.expanded-paper-api.v1"


def bar(sequence, start, close, **extra):
    payload = {
        "start": start,
        "end": start,
        "open": "100",
        "high": "110",
        "low": "90",
        "close": close,
        "volume": "0",
    } | extra
    return SimpleNamespace(sequence=sequence, payload=payload)


def read(monkeypatch, rows, *, key="FIXTURE|SPOT"):
    monkeypatch.setattr(option_candles, "series_key", lambda *args: key)
    session = MagicMock()
    session.scalars.return_value.all.return_value = rows
    trial = SimpleNamespace(id=uuid4(), cursor=10)
    return option_candles.read_candles(
        session, trial, SimpleNamespace(), "SPOT", date(2026, 11, 30), date(2026, 11, 30)
    )


def test_candles_keep_latest_revision_in_time_order_and_skip_incomplete(monkeypatch):
    rows = [
        bar(3, "2026-11-30T04:00:00Z", "101"),
        bar(4, "2026-11-30T03:55:00Z", "99"),
        bar(5, "2026-11-30T04:00:00Z", "102"),  # later revision of the first bar
        bar(6, "2026-11-30T04:05:00Z", "103", open=None),
    ]
    key, items, truncated, incomplete = read(monkeypatch, rows)
    assert key == "FIXTURE|SPOT" and not truncated and incomplete == 1
    assert [row["start"] for row in items] == ["2026-11-30T03:55:00Z", "2026-11-30T04:00:00Z"]
    assert items[1]["close"] == Decimal("102") and items[1]["revision_sequence"] == 5


def test_candles_report_truncation_and_reject_non_numeric_prices(monkeypatch):
    monkeypatch.setattr(option_candles, "MAX_CANDLE_ROWS", 1)
    rows = [bar(1, "2026-11-30T04:00:00Z", "1"), bar(2, "2026-11-30T04:05:00Z", "2")]
    assert read(monkeypatch, rows)[2] is True
    monkeypatch.setattr(option_candles, "MAX_CANDLE_ROWS", 5000)
    with pytest.raises(ValueError):
        read(monkeypatch, [bar(1, "2026-11-30T04:00:00Z", "not-a-number")])


def test_candles_without_a_preparation_are_empty(monkeypatch):
    assert read(monkeypatch, [], key=None) == (None, [], False, 0)


def test_candle_range_is_bounded(monkeypatch):
    monkeypatch.setattr(option_candles, "series_key", lambda *args: "FIXTURE|SPOT")
    with pytest.raises(ValueError):
        option_candles.read_candles(
            MagicMock(),
            SimpleNamespace(id=uuid4(), cursor=1),
            SimpleNamespace(),
            "SPOT",
            date(2026, 11, 1),
            date(2026, 12, 15),
        )
