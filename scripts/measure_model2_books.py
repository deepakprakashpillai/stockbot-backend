"""Discover and measure a read-only Nifty option-book observation sample."""

import argparse
import asyncio
import json
import os
from datetime import date, datetime, time, timedelta
from decimal import Decimal, DecimalException
from typing import Any

import httpx

from app.application.live.feed_measurement import BasketObservationMarker, require_marker_coverage
from app.cli.probe_live_market import _probe
from app.domain.live.values import canonical_hash
from app.domain.model2.market import EXCHANGE_ZONE
from app.domain.model2.models import Side
from app.domain.model2.parameters import Model2Parameters
from app.domain.model2.selection import short_strikes
from app.infrastructure.live.upstox.auth import UpstoxAuthenticationError, read_bearer
from app.infrastructure.live.upstox.quote_snapshot import quote_price
from app.infrastructure.live.upstox.rest import UpstoxMarketData, UpstoxMarketDataError
from scripts.check_upstox_connection import TOKEN_FILE

SPOT = "NSE_INDEX|Nifty 50"
VIX = "NSE_INDEX|India VIX"
CHECK_TIMES = ("09:15", "14:30", "15:20", "15:25")
MANIFEST_VERSION = "stockbot.model2-observation-manifest.v1"


def observation_legs(
    contracts: list[Any],
    today: date,
    spot: Decimal,
    vix: Decimal,
    *,
    requested_expiry: date | None,
) -> tuple[date, list[dict[str, Any]]]:
    eligible = []
    for row in contracts:
        if (
            not isinstance(row, dict)
            or row.get("underlying_key") != SPOT
            or row.get("segment") != "NSE_FO"
            or row.get("instrument_type") not in {"CE", "PE"}
            or not isinstance(row.get("expiry"), str)
        ):
            continue
        expiry = date.fromisoformat(row["expiry"])
        if expiry >= today and (requested_expiry is None or expiry == requested_expiry):
            eligible.append((expiry, row))
    if not eligible:
        raise ValueError("No exact listed Nifty expiry matched")
    expiry = min(day for day, _ in eligible)
    call, put = short_strikes(spot, vix)
    width = Model2Parameters().wing_width_points
    legs = []
    for role, strike, kind in (
        ("short_call", call, "CE"),
        ("call_wing", call + width, "CE"),
        ("short_put", put, "PE"),
        ("put_wing", put - width, "PE"),
    ):
        matches = [
            row
            for day, row in eligible
            if day == expiry
            and row.get("instrument_type") == kind
            and Decimal(str(row.get("strike_price"))) == strike
        ]
        if len(matches) != 1:
            raise ValueError("The selected strike was missing or ambiguous")
        key, lot = matches[0].get("instrument_key"), matches[0].get("lot_size")
        if (
            not isinstance(key, str)
            or not key.startswith("NSE_FO|")
            or type(lot) is not int
            or lot <= 0
        ):
            raise ValueError("Invalid contract key or lot size")
        legs.append({"role": role, "key": key, "strike": strike, "lot_size": lot})
    if len({leg["key"] for leg in legs}) != 4:
        raise ValueError("The exact legs must be distinct")
    return expiry, legs


def pinned_legs(contracts: list[Any], expiry: date, keys: tuple[str, ...]) -> list[dict[str, Any]]:
    if len(keys) != 4 or len(set(keys)) != 4:
        raise ValueError("Supply four distinct pinned keys")
    legs: list[dict[str, Any]] = []
    for key, (role, kind) in zip(
        keys,
        (("short_call", "CE"), ("call_wing", "CE"), ("short_put", "PE"), ("put_wing", "PE")),
        strict=True,
    ):
        matches = [
            row
            for row in contracts
            if isinstance(row, dict)
            and row.get("instrument_key") == key
            and row.get("underlying_key") == SPOT
            and row.get("segment") == "NSE_FO"
            and row.get("instrument_type") == kind
            and row.get("expiry") == expiry.isoformat()
        ]
        if len(matches) != 1:
            raise ValueError("Pinned key is missing or ambiguous for the exact expiry and leg type")
        lot = matches[0].get("lot_size")
        strike = Decimal(str(matches[0].get("strike_price")))
        if (
            type(lot) is not int
            or lot <= 0
            or not strike.is_finite()
            or strike <= 0
            or strike != int(strike)
        ):
            raise ValueError("Pinned contract has invalid strike or lot metadata")
        legs.append({"role": role, "key": key, "strike": int(strike), "lot_size": lot})
    short_call, call_wing, short_put, put_wing = (leg["strike"] for leg in legs)
    width = Model2Parameters().wing_width_points
    if call_wing - short_call != width or short_put - put_wing != width or short_put >= short_call:
        raise ValueError("Pinned legs do not match the Model 2 observation basket")
    return legs


def observation_manifest(
    session_date: date, expiry: date, legs: list[dict[str, Any]]
) -> dict[str, str]:
    identity = {
        "schema_version": MANIFEST_VERSION,
        "session_date": session_date.isoformat(),
        "expiry": expiry.isoformat(),
        "legs": legs,
    }
    return {
        "schema_version": MANIFEST_VERSION,
        "session_date": session_date.isoformat(),
        "sha256": canonical_hash(identity),
    }


async def run(
    expiry: date | None,
    duration: int,
    *,
    measure: bool,
    keys: tuple[str, ...] = (),
    check_at: tuple[str, ...] = (),
) -> dict[str, Any]:
    now = datetime.now(EXCHANGE_ZONE)
    today = now.date()
    markers = tuple(
        BasketObservationMarker(
            datetime.combine(today, time.fromisoformat(check), EXCHANGE_ZONE),
            closing=check in {"09:15", "14:30"},
        )
        for check in sorted(set(check_at))
    )
    require_marker_coverage(markers, now, duration)
    if keys and (expiry is None or expiry < today):
        raise ValueError("Pinned keys require an exact non-expired expiry")
    starts_before_expiry_open = (
        measure
        and expiry == today
        and bool(keys)
        and len(markers) == 1
        and markers[0].at.time() == time(9, 15)
        and timedelta(0) < markers[0].at - now <= timedelta(minutes=10)
    )
    async with httpx.AsyncClient(trust_env=False) as client, asyncio.timeout(20):
        reader = UpstoxMarketData(client, read_bearer(TOKEN_FILE), timeout=5)
        status = (await reader.market_status("NSE")).get("status")
        if (
            measure
            and status != "NORMAL_OPEN"
            and not (starts_before_expiry_open and status in {"PRE_OPEN_START", "PRE_OPEN_END"})
        ):
            return {"status": "MARKET_NOT_OPEN", "exchange_status": status}
        if keys and expiry is not None:
            expiry_day = expiry
            legs = pinned_legs(await reader.option_contracts(SPOT, expiry), expiry, keys)
            reference = {"source": "PINNED_KEYS"}
        else:
            quotes, contracts = await asyncio.gather(
                reader.full_quotes((SPOT, VIX)), reader.option_contracts(SPOT, expiry)
            )
            spot, vix = quote_price(quotes, SPOT), quote_price(quotes, VIX)
            expiry_day, legs = observation_legs(
                contracts, today, spot, vix, requested_expiry=expiry
            )
            reference = {
                "source": "REST_INDEX_SNAPSHOT",
                "received_at_ist": datetime.now(EXCHANGE_ZONE).isoformat(),
                "spot": str(spot),
                "vix": str(vix),
            }
    result = {
        "status": "CONTRACTS_RESOLVED",
        "scope": "READ_ONLY_OBSERVATION",
        "exchange_status": status,
        "expiry": expiry_day.isoformat(),
        "legs": legs,
        "manifest": observation_manifest(today, expiry_day, legs),
        "reference": reference,
    }
    if measure:
        basket = {
            leg["key"]: (
                Side.SELL if leg["role"].startswith("short_") else Side.BUY,
                leg["lot_size"],
            )
            for leg in legs
        }
        outcome = await _probe(
            tuple(basket),
            duration,
            measure_books=True,
            basket_legs=basket,
            markers=markers,
            require_open_status=starts_before_expiry_open,
        )
        result.update(status=outcome["status"], measurement=outcome)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expiry", type=date.fromisoformat, help="Require an exact listed expiry")
    parser.add_argument(
        "--keys", nargs=4, help="Pin short call, call wing, short put, and put wing in order"
    )
    parser.add_argument(
        "--measure", action="store_true", help="Measure the books while NSE is open"
    )
    parser.add_argument("--duration", type=int, default=1200)
    parser.add_argument(
        "--check-at",
        action="append",
        choices=CHECK_TIMES,
        default=[],
        help="Measure first qualifying pinned books at an IST clock marker (repeatable)",
    )
    args = parser.parse_args()
    if not 1 <= args.duration <= 1500:
        parser.error("--duration must be between 1 and 1500 seconds")
    if args.keys and not args.expiry:
        parser.error("--keys requires --expiry")
    if args.check_at and not args.measure:
        parser.error("--check-at requires --measure")
    os.environ.update(LIVE_DATA_ENABLED="true", UPSTOX_TOKEN_FILE=str(TOKEN_FILE))
    try:
        result = asyncio.run(
            run(
                args.expiry,
                args.duration,
                measure=args.measure,
                keys=tuple(args.keys or ()),
                check_at=tuple(args.check_at),
            )
        )
    except UpstoxAuthenticationError:
        result = {"status": "AUTH_FAILED"}
    except (TimeoutError, UpstoxMarketDataError):
        result = {"status": "UPSTOX_REQUEST_FAILED"}
    except DecimalException:
        result = {"status": "INVALID_NUMERIC_MARKET_DATA"}
    except ValueError as exc:
        result = {"status": "OBSERVATION_INPUT_REJECTED", "reason": str(exc)}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in {"CONTRACTS_RESOLVED", "MEASURED"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
