"""The synthetic upstream must produce packets accepted by the production decoder."""

import json
from decimal import Decimal

import pytest

from app.infrastructure.live.upstox.normalize import normalize_packet
from app.infrastructure.live.upstox.stream import FeedPacket
from scripts.model2_continuous_simulation import ENTRY_AT, KEYS, quote_packet


@pytest.mark.parametrize(
    "closing,expected",
    [(False, (Decimal("15.1"), Decimal("16.1"))), (True, (Decimal("7.1"), Decimal("8.1")))],
)
def test_synthetic_upstream_decodes_all_six_instruments(closing, expected):
    result = normalize_packet(
        FeedPacket(quote_packet(ENTRY_AT, closing, tick=2), ENTRY_AT, 1),
        allowed_keys=frozenset(KEYS),
        max_packet_bytes=1048576,
        connection_generation=2,
    )
    assert {row.instrument_key for row in result} == set(KEYS)
    option = next(row for row in result if row.instrument_key == "NSE_FO|101")
    fields = json.loads(option.payload_json)["fields"]
    assert (Decimal(fields["bid_price"]), Decimal(fields["ask_price"])) == expected
    assert fields["bid_units"] == fields["ask_units"] == 65
    assert option.connection_generation == 2
    assert option.origin.value == "WS_UPDATE"


def test_start_command_barrier_uses_the_same_clock_as_quotes():
    from datetime import UTC, datetime

    from app.domain.live.events import InputKind
    from scripts.model2_continuous_simulation import on_simulator_clock
    from scripts.verify_model2_postgres_fixture import pending

    event = pending(datetime.now(UTC), InputKind.COMMAND_BARRIER, {"command_id": "test-command"})
    corrected = on_simulator_clock(event, ENTRY_AT)
    assert corrected.observed_at == ENTRY_AT
    assert corrected.payload_json == event.payload_json
    assert corrected.kind == InputKind.COMMAND_BARRIER


def test_chart_warmup_has_ordered_valid_candles_before_the_stream():
    from scripts.model2_continuous_simulation import chart_warmup

    bars = chart_warmup(ENTRY_AT)
    assert len(bars) == 60
    assert all(a["time"] < b["time"] for a, b in zip(bars, bars[1:], strict=False))
    assert bars[-1]["time"] < ENTRY_AT.timestamp()
    assert all(
        b["low"] <= min(b["open"], b["close"]) <= max(b["open"], b["close"]) <= b["high"]
        for b in bars
    )
