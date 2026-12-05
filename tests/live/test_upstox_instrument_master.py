from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.db.models.live import LiveInstrumentSnapshot
from app.domain.live.metadata import InstrumentRequirement
from app.infrastructure.live.upstox.instrument_store import stage_manifest
from app.infrastructure.live.upstox.metadata import select_dated_instrument
from app.infrastructure.live.upstox.rest import UpstoxMarketData, UpstoxMarketDataError

_SESSION = date(2026, 1, 1)
_MIDDAY = datetime(2026, 1, 1, 6, tzinfo=UTC)
_EXPIRY = date(2026, 1, 8)
_INDEX = InstrumentRequirement("NSE_INDEX|fixture", "fixture", "NSE", "INDEX", "signal")
_OPTION = InstrumentRequirement(
    "NSE_FO|fixture-option",
    "fixture option",
    "NSE",
    "CE",
    "candidate",
    _EXPIRY,
    _INDEX.key,
    Decimal("0.01"),
)
_INDEX_ROW = {
    "instrument_key": _INDEX.key,
    "segment": "NSE_INDEX",
    "exchange": "NSE",
    "instrument_type": "INDEX",
}
_OPTION_ROW = {
    "instrument_key": _OPTION.key,
    "segment": "NSE_FO",
    "exchange": "NSE",
    "instrument_type": "CE",
    "underlying_key": _INDEX.key,
    "expiry": _EXPIRY.isoformat(),
    "lot_size": 10,
    "tick_size": 5,
}


def resolve(rows, requirement, *, fetched_at=_MIDDAY):
    return select_dated_instrument(
        rows,
        requirement,
        session_date=_SESSION,
        fetched_at=fetched_at,
        observed_at=_MIDDAY,
        max_age=timedelta(hours=8),
    )


def test_master_uses_exact_key_and_keeps_index_non_executable():
    index = resolve([_OPTION_ROW, _INDEX_ROW], _INDEX)
    assert index.lot_size is None and index.tick_size is None
    option = resolve([_INDEX_ROW, _OPTION_ROW], _OPTION)
    assert (option.lot_size, option.tick_size) == (10, Decimal("0.05"))


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([_INDEX_ROW], "uniquely"),
        ([_OPTION_ROW, _OPTION_ROW], "uniquely"),
        ([_OPTION_ROW | {"lot_size": 0}], "lot size"),
        ([_OPTION_ROW | {"expiry": "2026-01-15"}], "expiry"),
        ([_OPTION_ROW | {"instrument_type": "PE"}], "identity differs"),
    ],
)
def test_master_rejects_ambiguous_or_wrong_contract(rows, message):
    with pytest.raises(UpstoxMarketDataError, match=message):
        resolve(rows, _OPTION)


def test_prior_exchange_day_cannot_be_requalified_even_if_within_max_age():
    with pytest.raises(UpstoxMarketDataError, match="stale"):
        resolve([_INDEX_ROW], _INDEX, fetched_at=_MIDDAY - timedelta(hours=12))


@pytest.mark.asyncio
async def test_instrument_search_is_bounded_and_filters_to_exact_expiry():
    def serve(request):
        assert request.method == "GET"
        assert request.url.host == "api.upstox.com"
        assert request.url.path == "/v2/instruments/search"
        assert request.url.params["expiry"] == _EXPIRY.isoformat()
        assert request.url.params["records"] == "30"
        assert request.url.params["instrument_types"] == "CE"
        return httpx.Response(200, json={"status": "success", "data": [_OPTION_ROW]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        market = UpstoxMarketData(client, SecretStr("fixture"), timeout=1)
        assert await market.search_instruments(
            query="fixture option", exchange="NSE", instrument_type="CE", expiry=_EXPIRY
        ) == [_OPTION_ROW]


def exercise_manifest_storage(session):
    index = resolve([_INDEX_ROW], _INDEX)
    option = resolve([_OPTION_ROW], _OPTION)
    kwargs = dict(selection_reference="fixture-selection", fixture_only=True)
    first = stage_manifest(session, (index, option), **kwargs)
    assert stage_manifest(session, (option, index), **kwargs).id == first.id
    corrected = resolve([_OPTION_ROW | {"lot_size": 20}], _OPTION)
    assert stage_manifest(session, (corrected, index), **kwargs).id != first.id
    snapshots = session.scalars(
        select(LiveInstrumentSnapshot).where(
            LiveInstrumentSnapshot.provider_key.in_((_INDEX.key, _OPTION.key))
        )
    ).all()
    assert {row.lot_size for row in snapshots} == {None, 10, 20}


def test_verified_manifest_is_stable_and_preserves_corrections(postgres_factory):
    with postgres_factory.begin() as session:
        exercise_manifest_storage(session)
