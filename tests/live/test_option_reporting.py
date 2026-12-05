"""Money, exact evidence mismatch and open-versus-realized report boundaries."""

from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.application.live.option_reporting import expected_records, reconcile_report
from app.domain.live.algorithm import IntentAction
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputKind
from app.domain.live.option_execution import OptionAccount, OptionAttempt
from app.domain.live.option_settlement import settle_basket
from app.domain.live.option_strategy import OptionIndex, OptionPosition, PositionStatus
from tests.live.test_option_execution import NOW, attempt, event, filled
from tests.live.test_option_settlement import CLOSE, evidence

CAPITAL = Decimal(500000)


def closed_account(legs=2):
    pending = attempt(legs)
    account = OptionAccount().apply(filled(pending))
    request = pending.request.model_copy(update={"id": uuid4(), "action": IntentAction.EXIT})
    closing = OptionAttempt(
        request,
        event(10, 10, InputKind.INTENT_ACTIVATION),
        NOW + timedelta(seconds=9),
        timedelta(seconds=30),
        NOW,
    )
    return account.apply(filled(closing, start=10, sequence=12, closing=True))


def reconcile(account, position=None, *, change=None):
    records = deepcopy(expected_records(account, position))
    cash = (
        CAPITAL
        + sum((t.net_pnl for t in account.trades), Decimal(0))
        + sum((t.result.net_pnl for t in account.settlements), Decimal(0))
        + (account.entry.cash_flow if account.entry else Decimal(0))
    )
    persisted = {"currency": "INR", "starting_capital": CAPITAL, "cash": cash}
    if change:
        change(records, persisted)
    return reconcile_report(account, position, CAPITAL, persisted, records, pending_request=False)


@pytest.mark.parametrize("legs,net,fees", [(2, 125, 200), (4, 250, 400)])
def test_quote_report_separates_gross_fees_and_realized_net(legs, net, fees):
    report = reconcile(closed_account(legs))
    assert report.realized_net == net and report.realized_fees == fees
    assert report.realized_gross == net + fees and report.cash == CAPITAL + net
    assert report.held_entry_cash == 0


@pytest.mark.parametrize("hedge,entry_cash", [(False, 650), (True, -780)])
def test_credit_and_debit_open_cash_are_not_realized_profit(hedge, entry_cash):
    entry = filled(attempt(hedge=hedge))
    account = OptionAccount().apply(entry)
    position = OptionPosition(
        id=entry.request.position_id, basket=entry.request.basket, status=PositionStatus.OPEN
    )
    report = reconcile(account, position)
    assert report.cash == CAPITAL + entry_cash and report.held_entry_cash == entry_cash
    assert report.realized_gross == report.realized_net == report.realized_fees == 0


def test_official_settlement_uses_intrinsic_cash_and_does_not_invent_quote_exit_fills():
    entry = filled(attempt())
    proof = evidence("24750")
    result = settle_basket(
        entry.request.basket,
        entry.request.position_id,
        entry.cash_flow,
        proof,
        index=OptionIndex.NIFTY,
        at=proof.available_at,
        closes_at=CLOSE,
        fixture_only=True,
    )
    account = OptionAccount().apply(entry).settle(result)
    report = reconcile(account)
    assert report.realized_net == 650 - 250 * 65 - 200
    assert report.realized_fees == 200 and report.cash == CAPITAL + report.realized_net
    records = expected_records(account, None)
    assert len(records["fills"]) == 2 and len(records["settlements"]) == 1
    assert len(records["ledger"]) == 6


@pytest.mark.parametrize(
    "corruption",
    ["cash", "fees", "offsetting_ledger", "units", "duplicate_fill", "position", "missing_fill"],
)
def test_equal_totals_cannot_hide_changed_or_duplicate_evidence(corruption):
    def change(records, account):
        if corruption == "cash":
            account["cash"] += 1
        elif corruption == "fees":
            records["ledger"][-1]["amount"] += 1
        elif corruption == "offsetting_ledger":
            records["ledger"][0]["amount"] += 1
            records["ledger"][1]["amount"] -= 1
        elif corruption == "units":
            records["fills"][0]["units"] *= 2
        elif corruption == "duplicate_fill":
            records["fills"].append(records["fills"][0])
        elif corruption == "position":
            records["positions"][0]["realized_net"] += 1
        else:
            records["fills"].pop()

    with pytest.raises(LiveDomainError):
        reconcile(closed_account(), change=change)


def test_database_decimal_scale_does_not_change_reconciliation():
    def rescale(records, account):
        for rows in records.values():
            for row in rows:
                for key, value in row.items():
                    if isinstance(value, Decimal):
                        row[key] = value.quantize(Decimal("0.0000000000"))
        account["cash"] = account["cash"].quantize(Decimal("0.0000000000"))

    assert reconcile(closed_account(), change=rescale).realized_net == 125


def test_no_account_is_not_reported_as_funded_and_pending_account_loss_is_rejected():
    empty = OptionAccount()
    records = expected_records(empty, None)
    report = reconcile_report(empty, None, CAPITAL, None, records, pending_request=False)
    assert not report.initialized and report.cash is None
    with pytest.raises(LiveDomainError, match="missing"):
        reconcile_report(empty, None, CAPITAL, None, records, pending_request=True)
