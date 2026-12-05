"""Prepare or list persisted multi-index market inputs; never activate a strategy."""

import argparse
import asyncio
import json
from datetime import datetime
from decimal import Decimal

import httpx
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.domain.live.option_strategy import OptionIndex
from app.domain.model2.market import EXCHANGE_ZONE
from app.infrastructure.live.option_preparation import (
    OptionMarketProfile,
    collect_option_preparation,
)
from app.infrastructure.live.option_preparation_store import (
    list_option_preparations,
    preparation_summary,
    save_option_preparation,
)
from app.infrastructure.live.upstox.auth import UpstoxAuthenticationError, read_bearer
from app.infrastructure.live.upstox.rest import UpstoxMarketData, UpstoxMarketDataError


async def prepare(args: argparse.Namespace) -> dict[str, object]:
    settings = get_settings()
    if not settings.live_data_enabled:
        raise ValueError("LIVE_DATA_ENABLED is required for provider preparation")
    profile = OptionMarketProfile(
        index=OptionIndex(args.index),
        spot_key=args.spot_key,
        vix_key=args.vix_key,
        tick_factor=args.tick_factor,
        tick_reference=args.tick_reference,
    )
    day = datetime.now(EXCHANGE_ZONE).date()
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
        market = UpstoxMarketData(
            client,
            read_bearer(settings.upstox_token_file),
            settings.live_provider_read_timeout_seconds,
        )
        collected = await collect_option_preparation(market, profile, session_date=day)
    engine = create_engine(settings.database_url)
    try:
        with Session(engine) as session, session.begin():
            row = save_option_preparation(
                session,
                collected,
                owner=args.owner,
                subscription_cap=settings.option_max_instruments,
            )
            return preparation_summary(row)
    finally:
        engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("prepare")
    create.add_argument("--owner", required=True)
    create.add_argument("--index", choices=[item.value for item in OptionIndex], required=True)
    create.add_argument("--spot-key", required=True)
    create.add_argument("--vix-key", required=True)
    create.add_argument("--tick-factor", type=Decimal, required=True)
    create.add_argument("--tick-reference", required=True)
    listing = sub.add_parser("list")
    listing.add_argument("--owner", required=True)
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            result = asyncio.run(prepare(args))
        else:
            engine = create_engine(get_settings().database_url)
            try:
                with Session(engine) as session:
                    result = {
                        "items": list_option_preparations(
                            session, owner=args.owner, day=datetime.now(EXCHANGE_ZONE).date()
                        )
                    }
            finally:
                engine.dispose()
        print(json.dumps(result, sort_keys=True))
        return 0
    except (UpstoxAuthenticationError, UpstoxMarketDataError):
        print(json.dumps({"status": "BLOCKED", "reason": "UPSTOX_MARKET_PREPARATION_UNAVAILABLE"}))
    except ValueError:
        print(json.dumps({"status": "BLOCKED", "reason": "INVALID_OPTION_MARKET_PREPARATION"}))
    except SQLAlchemyError:
        print(json.dumps({"status": "BLOCKED", "reason": "POSTGRES_PREPARATION_UNAVAILABLE"}))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
