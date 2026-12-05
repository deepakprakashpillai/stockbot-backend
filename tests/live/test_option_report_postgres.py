"""Read-only HTTP financial/feed acceptance; requires disposable PostgreSQL."""

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.domain.live.events import InputKind
from app.domain.live.option_execution import terminal_cash_flow
from app.domain.live.option_settlement import settlement_times
from app.infrastructure.live.option_runtime import OptionRuntime
from app.infrastructure.live.option_settlement_store import save_publication
from tests.live.test_model6_paper import NOW, frame
from tests.live.test_model6_runtime_postgres import put_position
from tests.live.test_option_api_postgres import db_client
from tests.live.test_option_execution_postgres import input_at
from tests.live.test_option_settlement import evidence
from tests.live.test_option_settlement_postgres import install_settlement


@pytest.mark.parametrize("hedge", [False, True])
def test_open_report_preserves_cash_sign_and_scoped_feed_ignores_other_index(
    postgres_factory, hedge
):
    factory = postgres_factory
    trial_id, _, lease, _, basket = put_position(factory, hedge, await_expiry=False)
    install_settlement(factory)
    other = input_at(
        factory,
        lease,
        NOW + timedelta(seconds=2),
        kind=InputKind.QUOTE_PATCH,
        key="UNRELATED|OTHER_INDEX",
        payload={"fields": {"bid_price": "99999", "ask_price": "99999"}},
    )
    client = db_client(factory)
    path = f"/api/v1/option-trials/{trial_id}"
    response = client.get(path + "/report")
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["reconciliation"] == "MATCHED" and report["account_initialized"]
    assert report["realized_net"] == "0" and report["realized_fees"] == "0"
    assert Decimal(report["held_entry_cash"]) == (-900 if hedge else 750)
    assert float(report["cash"]) == 500000 + (-900 if hedge else 750)
    assert report["equity"] is None and report["unrealized_net"] is None
    assert len(report["fills"]) == 2 and not report["settlements"]
    feed = client.get(path + "/feed")
    assert feed.status_code == 200, feed.text
    status = feed.json()
    assert set(status["scoped_keys"]) == {leg.key for leg in basket.legs}
    assert status["last_scoped_update_sequence"] < other.sequence
    assert not status["execution_qualification_evaluated"]
    with factory.begin() as session:
        session.execute(
            text("UPDATE paper_accounts SET cash=cash+1 WHERE session_id=:sid"), {"sid": trial_id}
        )
    rejected = client.get(path + "/report")
    assert rejected.status_code == 409 and "failed reconciliation" in rejected.text


@pytest.mark.parametrize("hedge", [False, True])
def test_settlement_report_reconciles_official_evidence_without_quote_exit(postgres_factory, hedge):
    factory = postgres_factory
    trial_id, binding, lease, market, basket = put_position(factory, hedge)
    install_settlement(factory)
    close, _ = settlement_times(frame().calendar, binding.scope.expiry)
    at = close + timedelta(minutes=20)
    proof = evidence(
        "24000", expiry=binding.scope.expiry, published_at=at, verified_at=at, available_at=at
    )
    with factory.begin() as session:
        save_publication(session, proof)
    runtime = OptionRuntime(factory, lease, market=market)
    runtime.evaluate(input_at(factory, lease, at + timedelta(seconds=1)))
    client = db_client(factory)
    response = client.get(f"/api/v1/option-trials/{trial_id}/report")
    assert response.status_code == 200, response.text
    report = response.json()
    expected = (-900 if hedge else 750) + terminal_cash_flow(basket, proof.price) - 200
    assert report["reconciliation"] == "MATCHED"
    assert report["official_settlement_count"] == 1 and report["quote_closed_count"] == 0
    assert float(report["realized_net"]) == expected and float(report["cash"]) == 500000 + expected
    assert len(report["fills"]) == 2 and len(report["settlements"]) == 1
    assert report["settlements"][0]["result"]["evidence"]["source_sha256"] == proof.source_sha256
    assert len(report["ledger"]) == 6 and report["held_entry_cash"] == "0"
