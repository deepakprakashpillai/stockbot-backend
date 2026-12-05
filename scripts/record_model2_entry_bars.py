"""Record the current session's two completed Model 2 entry candles as JSON."""

import argparse
import asyncio
import json
from datetime import UTC, date, datetime, time
from time import monotonic_ns
from typing import Any

import httpx

from app.application.live.warmup import completed_bar_inputs
from app.domain.live.errors import LiveDomainError
from app.domain.model2.market import BAR_INTERVAL, EXCHANGE_ZONE
from app.infrastructure.live.upstox.auth import UpstoxAuthenticationError, read_bearer
from app.infrastructure.live.upstox.rest import UpstoxMarketData, UpstoxMarketDataError
from scripts.check_upstox_connection import TOKEN_FILE
from scripts.measure_model2_books import SPOT, VIX


async def record_entry_bars(reader: UpstoxMarketData, session_date: date) -> dict[str, Any]:
    end = datetime.combine(session_date, time(15, 20), tzinfo=EXCHANGE_ZONE)

    async def record(key: str) -> dict[str, Any]:
        rows = await reader.intraday_minutes(key, 5)
        received_at = datetime.now(UTC)
        inputs = (
            completed_bar_inputs(
                rows,
                instrument_key=key,
                interval=BAR_INTERVAL,
                received_at=received_at,
                ingress_monotonic_ns=monotonic_ns(),
                generation=1,
                warmup=False,
            )
            if rows
            else ()
        )
        matching = next((event for event in inputs if event.source_at == end), None)
        return {
            "instrument_key": key,
            "received_at": received_at.isoformat(),
            "capture_delay_seconds": (received_at - end).total_seconds(),
            "bar": json.loads(matching.payload_json) if matching else None,
        }

    bars = await asyncio.gather(record(SPOT), record(VIX))
    return {
        "status": "RECORDED" if all(item["bar"] for item in bars) else "ENTRY_BARS_MISSING",
        "scope": "READ_ONLY_OBSERVATION",
        "session_date": session_date.isoformat(),
        "target_bar_end": end.isoformat(),
        "bars": bars,
    }


async def run() -> dict[str, Any]:
    now = datetime.now(EXCHANGE_ZONE)
    if now.time() < time(15, 20):
        return {"status": "ENTRY_BAR_NOT_COMPLETE", "target_bar_end": "15:20 IST"}
    async with httpx.AsyncClient(trust_env=False) as client, asyncio.timeout(15):
        reader = UpstoxMarketData(client, read_bearer(TOKEN_FILE), timeout=4)
        return await record_entry_bars(reader, now.date())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connect", action="store_true", help="Read current candles from Upstox")
    args = parser.parse_args()
    if not args.connect:
        print(json.dumps({"status": "OFFLINE"}))
        return 0
    try:
        result = asyncio.run(run())
    except UpstoxAuthenticationError:
        result = {"status": "AUTH_FAILED"}
    except (TimeoutError, UpstoxMarketDataError):
        result = {"status": "CANDLE_REQUEST_FAILED"}
    except LiveDomainError:
        result = {"status": "INVALID_CANDLE_DATA"}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "RECORDED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
