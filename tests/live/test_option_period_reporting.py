"""Period attribution, midnight boundaries and partial ISO weeks."""

from datetime import date, datetime, timedelta
from uuid import uuid4

import pytest

from app.application.live.option_period_reporting import (
    activity_period,
    expiry_period,
    period_bounds,
)
from app.domain.live.algorithm import IntentAction
from app.domain.live.events import InputKind
from app.domain.live.option_execution import OptionAccount, OptionAttempt
from app.domain.live.option_settlement import settle_basket
from app.domain.live.option_strategy import OptionIndex
from app.domain.model2.market import EXCHANGE_ZONE
from tests.live.test_option_execution import NOW, attempt, event, filled
from tests.live.test_option_settlement import CLOSE, evidence


def overnight(exit_at=None):
    pending = attempt()
    entry = filled(pending)
    at = exit_at or NOW + timedelta(days=1, seconds=11)
    seconds = int((at - NOW).total_seconds()) - 1
    request = pending.request.model_copy(update={"id": uuid4(), "action": IntentAction.EXIT})
    closing = OptionAttempt(
        request,
        event(10, seconds, InputKind.INTENT_ACTIVATION),
        NOW + timedelta(seconds=seconds - 1),
        timedelta(seconds=30),
        NOW,
    )
    return (
        OptionAccount()
        .apply(entry)
        .apply(filled(closing, start=seconds, sequence=12, closing=True))
    )


def test_overnight_entry_cash_is_separate_from_profit_on_the_closing_day():
    account = overnight()
    first = activity_period(account, date(2026, 11, 30), date(2026, 11, 30))
    last = activity_period(account, date(2026, 12, 1), date(2026, 12, 1))
    assert first["totals"]["cash_flow"] == 650 and first["totals"]["realized_net"] == 0
    assert first["closed_trades"] == []
    assert last["totals"]["cash_flow"] == -525
    assert last["totals"]["realized_net"] == 125 and last["totals"]["realized_fees"] == 200
    assert last["totals"]["entry_cash_flow"] == 0 and last["totals"]["quote_closed_count"] == 1
    all_days = activity_period(account, date(2026, 11, 30), date(2026, 12, 1))
    assert all_days["totals"]["cash_flow"] == all_days["totals"]["realized_net"] == 125


def test_ist_midnight_is_in_the_next_day_only():
    at = datetime(2026, 12, 1, tzinfo=EXCHANGE_ZONE)
    account = overnight(at)
    assert (
        activity_period(account, date(2026, 11, 30), date(2026, 11, 30))["totals"][
            "quote_closed_count"
        ]
        == 0
    )
    assert (
        activity_period(account, date(2026, 12, 1), date(2026, 12, 1))["totals"][
            "quote_closed_count"
        ]
        == 1
    )


def test_settlement_is_realized_on_application_not_expiry_and_is_not_a_quote_exit():
    entry = filled(attempt())
    at = datetime(2026, 12, 2, tzinfo=EXCHANGE_ZONE)
    proof = evidence("24750", verified_at=at, available_at=at)
    result = settle_basket(
        entry.request.basket,
        entry.request.position_id,
        entry.cash_flow,
        proof,
        index=OptionIndex.NIFTY,
        at=at,
        closes_at=CLOSE,
        fixture_only=True,
    )
    account = OptionAccount().apply(entry).settle(result)
    expiry = activity_period(account, date(2026, 12, 1), date(2026, 12, 1))
    applied = activity_period(account, date(2026, 12, 2), date(2026, 12, 2))
    assert expiry["totals"]["realized_net"] == 0
    assert applied["totals"]["realized_net"] == result.net_pnl
    assert (
        applied["totals"]["official_settlement_count"] == 1
        and applied["totals"]["quote_closed_count"] == 0
    )
    assert applied["closed_trades"][0]["exit_source_sequence"] is None
    assert applied["closed_trades"][0]["official_evidence"]["source_sha256"] == proof.source_sha256
    assert expiry_period(account, date(2026, 12, 1)) == (date(2026, 11, 30), date(2026, 12, 2))


def test_open_hedge_debit_is_activity_without_realized_fees_or_profit():
    account = OptionAccount().apply(filled(attempt(hedge=True)))
    report = activity_period(account, date(2026, 11, 30), date(2026, 12, 1))
    assert report["totals"]["entry_cash_flow"] == report["totals"]["cash_flow"] == -780
    assert report["totals"]["realized_net"] == report["totals"]["realized_fees"] == 0
    assert report["closed_trades"] == []


def test_partial_iso_weeks_include_empty_days_and_preserve_totals():
    account = overnight()
    report = activity_period(account, date(2026, 11, 29), date(2026, 12, 8), grouping="ISO_WEEK")
    assert [row["bucket_start"] for row in report["buckets"]] == [
        date(2026, 11, 23),
        date(2026, 11, 30),
        date(2026, 12, 7),
    ]
    assert report["buckets"][0]["included_from_day"] == date(2026, 11, 29)
    assert report["buckets"][-1]["included_to_day"] == date(2026, 12, 8)
    for field in ("cash_flow", "realized_net", "realized_fees"):
        assert sum(row[field] for row in report["buckets"]) == report["totals"][field]
    assert report["totals"]["realized_net"] == 125


@pytest.mark.parametrize(
    "first,last",
    [
        (date(2026, 12, 1), date(2026, 11, 30)),
        (date(2026, 1, 1), date(2027, 1, 2)),
        (date.max, date.max),
    ],
)
def test_invalid_or_oversized_ranges_are_rejected(first, last):
    with pytest.raises(ValueError):
        period_bounds(first, last)
