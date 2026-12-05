"""Diagnose Upstox access from the Mac terminal without exposing credentials."""

import argparse
import asyncio
import json
import socket
from contextlib import aclosing
from pathlib import Path
from typing import Any

import httpx

from app.infrastructure.live.upstox.auth import UpstoxAuthenticationError, read_bearer
from app.infrastructure.live.upstox.decoder import decode_packet
from app.infrastructure.live.upstox.rest import UpstoxMarketData, UpstoxMarketDataError
from app.infrastructure.live.upstox.stream import packets

HOST = "api.upstox.com"
INDEX = "NSE_INDEX|Nifty Bank"
TOKEN_FILE = Path(__file__).resolve().parents[1] / "data/credentials/upstox-token.json"


async def probe() -> dict[str, Any]:
    evidence: dict[str, Any] = {"api_dns": "RESOLVED", "api_tcp": "CONNECTED"}
    try:
        bearer = read_bearer(TOKEN_FILE)
    except UpstoxAuthenticationError:
        return evidence | {"status": "STAGED_TOKEN_UNAVAILABLE"}

    async with httpx.AsyncClient(trust_env=False) as client:
        reader = UpstoxMarketData(client, bearer, timeout=4)
        try:
            async with asyncio.timeout(8):
                market = await reader.market_status("NSE")
        except UpstoxAuthenticationError:
            return evidence | {"status": "TOKEN_REJECTED"}
        except (TimeoutError, UpstoxMarketDataError):
            return evidence | {"status": "MARKET_STATUS_REQUEST_FAILED"}

        status = market.get("status")
        evidence.update(
            market_status_request="PASSED",
            exchange_status=status if isinstance(status, str) else None,
        )
        stream = packets(
            reader,
            (INDEX,),
            instrument_limit=1,
            open_timeout=5,
            read_timeout=6,
            max_packet_bytes=1024 * 1024,
        )
        count = 0
        try:
            async with asyncio.timeout(15), aclosing(stream):
                async for packet in stream:
                    count += 1
                    try:
                        frame = decode_packet(
                            packet, allowed_keys=frozenset({INDEX}), max_packet_bytes=1024 * 1024
                        )
                    except UpstoxMarketDataError:
                        return evidence | {
                            "status": "STREAM_DECODE_FAILED",
                            "stream_packets": count,
                        }
                    if frame.quotes:
                        return evidence | {
                            "status": "QUOTE_RECEIVED",
                            "stream_packets": count,
                            "instrument": INDEX,
                        }
        except UpstoxAuthenticationError:
            return evidence | {"status": "FEED_AUTH_REJECTED"}
        except (TimeoutError, UpstoxMarketDataError):
            if not count:
                return evidence | {"status": "NO_STREAM_PACKET", "stream_packets": 0}
        return evidence | {"status": "STREAM_PACKET_ONLY", "stream_packets": count}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--network-only", action="store_true", help="Check DNS and TCP without the credential"
    )
    args = parser.parse_args()
    try:
        with socket.create_connection((HOST, 443), timeout=4):
            pass
    except socket.gaierror as exc:
        result = {"status": "DNS_FAILED", "target": HOST, "error_code": exc.errno}
    except OSError:
        result = {"status": "TCP_FAILED", "target": HOST, "port": 443}
    else:
        result = (
            {"status": "NETWORK_OK", "target": HOST, "port": 443}
            if args.network_only
            else asyncio.run(probe())
        )
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in {"NETWORK_OK", "QUOTE_RECEIVED", "STREAM_PACKET_ONLY"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
