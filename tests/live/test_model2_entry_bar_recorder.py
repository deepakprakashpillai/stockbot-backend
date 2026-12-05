from datetime import UTC, date, datetime
from unittest.mock import Mock

import pytest

from app.infrastructure.live.upstox.rest import UpstoxMarketData
from scripts import record_model2_entry_bars


@pytest.mark.asyncio
@pytest.mark.parametrize("include_vix", [True, False])
async def test_recorder_uses_the_exact_intraday_entry_bars(monkeypatch, include_vix):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 23, 9, 50, 1, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(record_model2_entry_bars, "datetime", Clock)
    calls = []
    spot_key = "NSE_INDEX|Nifty 50"
    vix_key = "NSE_INDEX|India VIX"

    def read_candles(key, interval):
        assert key in {spot_key, vix_key} and interval == 5
        calls.append(key)
        rows = [
            ["2026-11-23T15:20:00+05:30", 12, 14, 10, 13, 0, 0],
            ["2026-11-23T15:10:00+05:30", 10, 13, 9, 11, 0, 0],
        ]
        if key == spot_key or include_vix:
            rows.append(["2026-11-23T15:15:00+05:30", 11, 14, 10, 12, 0, 0])
        return rows

    reader = Mock(spec=UpstoxMarketData)
    reader.intraday_minutes.side_effect = read_candles
    result = await record_model2_entry_bars.record_entry_bars(reader, date(2026, 11, 23))

    assert set(calls) == {spot_key, vix_key}
    assert result["status"] == ("RECORDED" if include_vix else "ENTRY_BARS_MISSING")
    assert result["target_bar_end"] == "2026-11-23T15:20:00+05:30"
    spot, vix = result["bars"]
    assert spot["bar"]["start"] == "2026-11-23T09:45:00Z"
    assert spot["bar"]["end"] == "2026-11-23T09:50:00Z"
    assert spot["bar"]["close"] == "12"
    assert spot["capture_delay_seconds"] == vix["capture_delay_seconds"] == 1
    assert (vix["bar"] is not None) is include_vix
