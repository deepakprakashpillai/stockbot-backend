from dataclasses import replace

import pytest

from app.application.live.option_measurement import measure_inputs
from app.domain.live.events import InputKind, InputOrigin
from tests.live.test_option_execution import event


def patch(sequence, seconds=0, fields=None, *, origin=InputOrigin.WS_UPDATE, generation=1):
    return replace(
        event(sequence, seconds, InputKind.QUOTE_PATCH, generation),
        instrument_key="TEST|PE",
        origin=origin,
        payload={
            "fields": fields
            or {"bid_price": "10", "ask_price": "12", "bid_units": 65, "ask_units": 75}
        },
    )


def test_only_scoped_forward_book_updates_count_and_spreads_use_causal_fields():
    rows = [
        patch(1, origin=InputOrigin.WS_INITIAL_SNAPSHOT),
        patch(2),
        patch(3, 2, {"bid_price": "11"}),
        replace(patch(4, 3), instrument_key="OTHER"),
    ]
    result = measure_inputs(rows, {"TEST|PE", "MISSING"})
    book = result["books"]["TEST|PE"]
    assert book["updates"] == 2 and book["spread_points"]["min"] == 1
    assert book["gap_seconds"]["max"] == 2 and book["bid_quantity"]["min"] == 65
    assert result["observed_day_count"] == 1 and result["keys_without_book_updates"] == ["MISSING"]
    assert not result["execution_qualification_evaluated"]


@pytest.mark.parametrize("cause", ["gap", "generation", "stale"])
def test_spreads_do_not_cross_gap_generation_or_stale_field_boundaries(cause):
    rows = [patch(1)]
    if cause == "gap":
        rows.append(event(2, 1, InputKind.GAP))
    rows.append(
        patch(
            3,
            31 if cause == "stale" else 2,
            {"bid_price": "11"},
            generation=2 if cause == "generation" else 1,
        )
    )
    result = measure_inputs(rows, {"TEST|PE"})
    assert result["books"]["TEST|PE"]["spread_points"]["min"] == 2
    assert len(result["capture_gaps"]) == (1 if cause == "gap" else 0)


def test_clock_or_sequence_reversal_and_budget_overflow_reject_complete_measurement(monkeypatch):
    for rows in ([patch(2), patch(1, 1)], [patch(1), patch(2, -1)]):
        with pytest.raises(ValueError):
            measure_inputs(rows, {"TEST|PE"})
    monkeypatch.setattr("app.application.live.option_measurement.MAX_MEASUREMENT_ROWS", 1)
    with pytest.raises(ValueError):
        measure_inputs([patch(1), patch(2, 1)], {"TEST|PE"})


def test_empty_capture_does_not_invent_measurement_days():
    result = measure_inputs([], {"TEST|PE"})
    assert result["observed_day_count"] == 0 and not result["books"]
    assert result["policy_acceptance"] == "PARTNER_REVIEW_REQUIRED"
