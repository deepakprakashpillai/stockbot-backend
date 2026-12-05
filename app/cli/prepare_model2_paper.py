"""Pin a provisional Model 2 paper setup for one expiry-eve cycle."""

import argparse
import asyncio
import json
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.api.schemas.live_trials import LiveTrialCreate
from app.application.algorithms import sync_registry
from app.application.live.model2_admission import (
    ADAPTER,
    CAPITAL,
    FEATURE,
    PAPER,
    SPOT,
    VIX,
    model2_preflight,
    supported_version,
)
from app.core.config import get_settings
from app.db.models.algorithms import AlgorithmVersion
from app.db.models.live import LivePolicy
from app.domain.live.metadata import InstrumentRequirement
from app.domain.live.trial import TrialMode
from app.domain.live.values import canonical_hash
from app.domain.model2.execution import ALGORITHM_KEY
from app.domain.model2.market import EXCHANGE_ZONE
from app.domain.model2.selection import short_strikes
from app.infrastructure.live.upstox.auth import read_bearer
from app.infrastructure.live.upstox.instrument_store import stage_manifest
from app.infrastructure.live.upstox.metadata import (
    DatedInstrument,
    select_dated_instrument,
    utc_from_milliseconds,
)
from app.infrastructure.live.upstox.quote_snapshot import quote_price
from app.infrastructure.live.upstox.rest import UpstoxMarketData


def _normal_session(rows: list[Any], day: date) -> bool:
    bounds = [
        (
            utc_from_milliseconds(row["start_time"]).astimezone(EXCHANGE_ZONE),
            utc_from_milliseconds(row["end_time"]).astimezone(EXCHANGE_ZONE),
        )
        for row in rows
        if isinstance(row, dict) and row.get("exchange") == "NFO"
    ]
    return bounds == [
        (
            datetime.combine(day, time(9, 15), EXCHANGE_ZONE),
            datetime.combine(day, time(15, 30), EXCHANGE_ZONE),
        )
    ]


def subscription_keys(
    contracts: list[Any], quotes: dict[str, Any], expiry: date, limit: int
) -> tuple[str, ...]:
    if limit < 4:
        raise ValueError("The subscription limit must allow two indices and four options")
    call, put = short_strikes(quote_price(quotes, SPOT), quote_price(quotes, VIX))
    candidates: dict[tuple[str, int], str] = {}
    for row in contracts:
        if (
            not isinstance(row, dict)
            or row.get("underlying_key") != SPOT
            or row.get("expiry") != expiry.isoformat()
            or row.get("instrument_type") not in {"CE", "PE"}
        ):
            continue
        strike = Decimal(str(row["strike_price"]))
        if strike.is_finite() and strike == strike.to_integral_value():
            identity = (row["instrument_type"], int(strike))
            if identity in candidates:
                raise ValueError("Ambiguous listed option strike for the selected expiry")
            candidates[identity] = row["instrument_key"]
    keys: dict[str, None] = {}
    for offset in (0, -50, 50, -100, 100, -150, 150):
        four = (
            candidates.get(("CE", call + offset)),
            candidates.get(("CE", call + offset + 200)),
            candidates.get(("PE", put + offset)),
            candidates.get(("PE", put + offset - 200)),
        )
        if any(key is None for key in four):
            if offset == 0:
                raise ValueError(
                    "The reference spot and VIX did not identify a complete option basket"
                )
            continue
        proposed = keys | {key: None for key in four if key is not None}
        if len(proposed) <= limit:
            keys = proposed
    return tuple(keys)


async def collect(
    expiry: date, keys: tuple[str, ...], reference: str
) -> tuple[tuple[DatedInstrument, ...], dict[str, Any]]:
    settings = get_settings()
    entry = datetime.now(EXCHANGE_ZONE).date()
    if not entry < expiry <= entry + timedelta(days=7):
        raise ValueError("Prepare on the trading day immediately before the selected expiry")
    if keys and (
        not 4 <= len(keys) <= settings.live_max_instruments - 2 or len(set(keys)) != len(keys)
    ):
        raise ValueError("Supply distinct option keys within the configured subscription limit")
    days = [entry + timedelta(days=offset) for offset in range((expiry - entry).days + 1)]
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
        market = UpstoxMarketData(
            client,
            read_bearer(settings.upstox_token_file),
            settings.live_provider_read_timeout_seconds,
        )
        schedules = [await market.market_timings(day) for day in days]
        contracts = await market.option_contracts(SPOT, expiry)
        if not keys:
            keys = subscription_keys(
                contracts,
                await market.full_quotes((SPOT, VIX)),
                expiry,
                settings.live_max_instruments - 2,
            )
        indices = [
            await market.search_instruments(
                query=key.partition("|")[2], exchange="NSE", instrument_type="INDEX"
            )
            for key in (SPOT, VIX)
        ]
    if not _normal_session(schedules[0], entry) or not _normal_session(schedules[-1], expiry):
        raise ValueError("Upstox did not confirm two normal NFO sessions")
    if any(
        isinstance(row, dict) and row.get("exchange") == "NFO"
        for schedule in schedules[1:-1]
        for row in schedule
    ):
        raise ValueError("An intervening NFO session prevents expiry-eve admission")
    now = datetime.now(UTC)

    def qualify(rows: list[Any], requirement: InstrumentRequirement) -> DatedInstrument:
        return select_dated_instrument(
            rows,
            requirement,
            session_date=entry,
            fetched_at=now,
            observed_at=now,
            max_age=timedelta(seconds=settings.live_metadata_max_age_seconds),
        )

    snapshots = [
        qualify(rows, InstrumentRequirement(key, key.partition("|")[2], "NSE", "INDEX", role))
        for rows, key, role in zip(indices, (SPOT, VIX), ("spot", "vix"), strict=True)
    ]
    for key in keys:
        matches = [
            row for row in contracts if isinstance(row, dict) and row.get("instrument_key") == key
        ]
        if len(matches) != 1:
            raise ValueError(
                "Each pinned key must identify one listed NIFTY option at the sourced expiry"
            )
        option_type = matches[0].get("instrument_type")
        if option_type not in ("CE", "PE"):
            raise ValueError("Expected a call or put option")
        snapshot = qualify(
            matches,
            InstrumentRequirement(
                key, key, "NSE", option_type, "option", expiry, SPOT, Decimal("0.01")
            ),
        )
        if snapshot.tick_size != Decimal("0.05"):
            raise ValueError("Upstox tick does not match the NSE ₹0.05 index option tick")
        snapshots.append(replace(snapshot, source="option-contracts-v2"))
    return tuple(snapshots), {
        "entry_session": entry.isoformat(),
        "expiry": expiry.isoformat(),
        "schedule_reference": reference,
        "upstox_timing_hash": canonical_hash(schedules),
        "model2_provisional": True,
    }


def persist_setup(
    session: Session,
    snapshots: tuple[DatedInstrument, ...],
    calendar: dict[str, Any],
) -> LiveTrialCreate:
    sync_registry(session, commit=False)
    version = next(
        (
            row
            for row in session.scalars(
                select(AlgorithmVersion)
                .where(AlgorithmVersion.algorithm_key == ALGORITHM_KEY)
                .order_by(AlgorithmVersion.version_number.desc())
            )
            if supported_version(row)
        ),
        None,
    )
    if version is None:
        raise ValueError("Enable MODEL2_ENABLED to register the primary Model 2 version")
    manifest = stage_manifest(
        session,
        snapshots,
        selection_reference=calendar["schedule_reference"],
        fixture_only=False,
        model2_provisional=True,
    )

    def save_policy(kind: str, body: dict[str, Any]) -> UUID:
        digest = canonical_hash(body)
        session.execute(
            insert(LivePolicy)
            .values(
                id=uuid4(),
                kind=kind,
                version=ADAPTER,
                body=body,
                body_hash=digest,
                fixture_only=False,
            )
            .on_conflict_do_nothing(constraint="uq_live_policy_hash")
        )
        return session.execute(
            select(LivePolicy.id).where(LivePolicy.body_hash == digest)
        ).scalar_one()

    setup = LiveTrialCreate(
        name="Model 2 paper",
        mode=TrialMode.PAPER,
        algorithm_version_id=version.id,
        live_adapter_version=ADAPTER,
        instrument_manifest_id=manifest.id,
        feature_policy_id=save_policy("FEATURE", FEATURE),
        paper_policy_id=save_policy("PAPER", PAPER),
        calendar_snapshot_id=save_policy("CALENDAR", calendar | {"manifest_id": str(manifest.id)}),
        starting_capital=CAPITAL,
    )
    if blockers := model2_preflight(session, setup.model_dump()):
        raise ValueError(", ".join(blockers))
    return setup


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expiry", type=date.fromisoformat, required=True)
    parser.add_argument(
        "--schedule-reference", required=True, help="NSE calendar or expiry reference"
    )
    parser.add_argument(
        "option_keys", nargs="*", help="Optional explicit Upstox option keys for the expiry"
    )
    args = parser.parse_args()
    engine = create_engine(get_settings().database_url)
    try:
        snapshots, calendar = asyncio.run(
            collect(args.expiry, tuple(args.option_keys), args.schedule_reference)
        )
        with Session(engine) as session, session.begin():
            body = persist_setup(session, snapshots, calendar)
        print(json.dumps({"trial_create": body.model_dump(mode="json"), "counted_trial": False}))
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
