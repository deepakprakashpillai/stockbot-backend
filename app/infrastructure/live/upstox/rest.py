"""Bounded read-only calls to the Upstox market-data API."""

import asyncio
import json
import random
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from pydantic import SecretStr

from app.infrastructure.live.upstox.auth import UpstoxAuthenticationError

_BASE_URL = "https://api.upstox.com"
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_MAX_RETRY_DELAY = 5.0


class UpstoxMarketDataError(RuntimeError):
    """Sanitized provider failure with no response body or request URL."""


def _instrument_key(key: str) -> str:
    segment, separator, symbol = key.partition("|")
    if not separator or not segment or not symbol or len(key) > 250:
        raise ValueError("An actual provider instrument key is required")
    if not all(c.isalnum() or c == "_" for c in segment) or any(
        c in ",|\r\n" or not c.isprintable() for c in symbol
    ):
        raise ValueError("Invalid provider instrument key")
    return key


def _retry_delay(retry_after: str | None, attempt: int) -> float:
    if retry_after is not None:
        try:
            if retry_after.isascii() and retry_after.isdecimal():
                return float(int(retry_after))
            deadline = parsedate_to_datetime(retry_after)
            return max(0.0, (deadline - datetime.now(UTC)).total_seconds())
        except (OverflowError, TypeError, ValueError):
            pass
    return (0.25 * (1 << attempt)) + random.uniform(0, 0.25)


class UpstoxMarketData:
    """Each public call has a fixed market-data path. Redirects are disabled."""

    def __init__(self, client: httpx.AsyncClient, bearer: SecretStr, timeout: float) -> None:
        if not 0 < timeout <= 60:
            raise ValueError("Upstox timeout is outside the supported range")
        self._client = client
        self._bearer = bearer
        self._timeout = timeout

    async def authorize_feed(self) -> SecretStr:
        data = await self._get("/v3/feed/market-data-feed/authorize")
        uri = data.get("authorized_redirect_uri") if isinstance(data, dict) else None
        if not isinstance(uri, str) or not uri:
            raise UpstoxMarketDataError("Upstox returned no authorized feed address")
        try:
            address = urlsplit(uri)
            allowed = (
                address.scheme == "wss"
                and re.fullmatch(
                    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.upstox\.com", address.hostname or ""
                )
                and address.port in (None, 443)
                and address.username is None
                and address.password is None
                and address.path == "/market-data-feeder/v3/upstox-developer-api/feeds"
                and address.query
                and not address.fragment
                and uri.isascii()
                and all(33 <= ord(char) <= 126 for char in uri)
            )
        except ValueError:
            allowed = False
        if not allowed:
            raise UpstoxMarketDataError("Upstox returned an unsupported feed address")
        return SecretStr(uri)

    async def full_quotes(self, keys: tuple[str, ...]) -> dict[str, Any]:
        if not 1 <= len(keys) <= 32 or len(set(keys)) != len(keys):
            raise ValueError("A quote request requires 1–32 distinct instruments")
        data = await self._get(
            "/v2/market-quote/quotes", {"instrument_key": ",".join(map(_instrument_key, keys))}
        )
        if not isinstance(data, dict):
            raise UpstoxMarketDataError("Upstox quote data has an invalid shape")
        return data

    async def option_contracts(self, underlying: str, expiry: date | None = None) -> list[Any]:
        params = {"instrument_key": _instrument_key(underlying)}
        if expiry is not None:
            params["expiry_date"] = expiry.isoformat()
        data = await self._get(
            "/v2/option/contract",
            params,
        )
        if not isinstance(data, list):
            raise UpstoxMarketDataError("Upstox contract data has an invalid shape")
        return data

    async def search_instruments(
        self, *, query: str, exchange: str, instrument_type: str, expiry: date | None = None
    ) -> list[Any]:
        if not 1 <= len(query.strip()) <= 50 or not query.isprintable():
            raise ValueError("Upstox metadata requires an explicit instrument search string")
        if exchange not in {"NSE", "BSE", "MCX"}:
            raise ValueError("Unsupported metadata exchange")
        if instrument_type not in {"INDEX", "FUT", "CE", "PE"}:
            raise ValueError("Unsupported metadata instrument type")
        if (instrument_type == "INDEX") != (expiry is None):
            raise ValueError("Derivatives require an exact expiry date")
        params = {
            "query": query,
            "exchanges": exchange,
            "segments": {"CE": "OPT", "PE": "OPT"}.get(instrument_type, instrument_type),
            "instrument_types": instrument_type,
            "page_number": "1",
            "records": "30",
        }
        if expiry is not None:
            params["expiry"] = expiry.isoformat()
        data = await self._get("/v2/instruments/search", params)
        if not isinstance(data, list) or len(data) > 30:
            raise UpstoxMarketDataError("Upstox instrument search has an invalid shape")
        return data

    async def market_status(self, exchange: str) -> dict[str, Any]:
        if exchange not in {"NSE", "BSE", "MCX"}:
            raise ValueError("Unsupported Upstox exchange")
        data = await self._get(f"/v2/market/status/{exchange}")
        if not isinstance(data, dict):
            raise UpstoxMarketDataError("Upstox market status has an invalid shape")
        return data

    async def market_timings(self, session_date: date) -> list[Any]:
        data = await self._get(f"/v2/market/timings/{session_date.isoformat()}")
        if not isinstance(data, list):
            raise UpstoxMarketDataError("Upstox market timings have an invalid shape")
        return data

    async def market_holidays(self, session_date: date) -> list[Any]:
        data = await self._get(f"/v2/market/holidays/{session_date.isoformat()}")
        if not isinstance(data, list):
            raise UpstoxMarketDataError("Upstox holiday data has an invalid shape")
        return data

    async def minute_history(self, key: str, interval: int, start: date, end: date) -> list[Any]:
        if (
            type(interval) is not int
            or not 1 <= interval <= 300
            or not 0 <= (end - start).days <= 30
        ):
            raise ValueError("Invalid interval or date range for bounded minute history")
        encoded = quote(_instrument_key(key), safe="")
        data = await self._get(
            f"/v3/historical-candle/{encoded}/minutes/{interval}/{end.isoformat()}/{start.isoformat()}"
        )
        return _candle_rows(data)

    async def intraday_minutes(self, key: str, interval: int) -> list[Any]:
        if type(interval) is not int or not 1 <= interval <= 300:
            raise ValueError("Invalid interval for intraday minute candles")
        encoded = quote(_instrument_key(key), safe="")
        data = await self._get(f"/v3/historical-candle/intraday/{encoded}/minutes/{interval}")
        return _candle_rows(data)

    async def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        headers = {
            "Authorization": f"Bearer {self._bearer.get_secret_value()}",
            "Accept": "application/json",
            "User-Agent": "StockBOT Market Data",
        }
        for attempt in range(3):
            delay = _retry_delay(None, attempt)
            try:
                async with asyncio.timeout(self._timeout):
                    async with self._client.stream(
                        "GET",
                        _BASE_URL + path,
                        headers=headers,
                        params=params,
                        follow_redirects=False,
                        timeout=self._timeout,
                    ) as response:
                        status = response.status_code
                        if status == 401:
                            raise UpstoxAuthenticationError(
                                "Upstox rejected the market-data bearer"
                            )
                        if status == 403:
                            raise UpstoxMarketDataError("Upstox denied market-data access")
                        if status == 200:
                            return await _read_data(response)
                        if status == 429:
                            delay = _retry_delay(response.headers.get("retry-after"), attempt)
                        elif not 500 <= status < 600:
                            raise UpstoxMarketDataError(f"Unexpected Upstox HTTP status {status}")
            except (httpx.TransportError, TimeoutError):
                pass
            if attempt == 2 or delay > _MAX_RETRY_DELAY:
                break
            await asyncio.sleep(delay)
        raise UpstoxMarketDataError("Upstox market data did not respond within the retry budget")


def _candle_rows(data: Any) -> list[Any]:
    candles = data.get("candles") if isinstance(data, dict) else None
    if not isinstance(candles, list):
        raise UpstoxMarketDataError("Upstox history has an invalid shape")
    return candles


async def _read_data(response: httpx.Response) -> Any:
    payload = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=65_536):
        if len(payload) + len(chunk) > _MAX_RESPONSE_BYTES:
            raise UpstoxMarketDataError("Upstox response exceeded the size limit")
        payload.extend(chunk)
    try:
        body = json.loads(payload, parse_float=Decimal)
    except (ValueError, RecursionError):
        raise UpstoxMarketDataError("Upstox returned invalid market-data JSON") from None
    if not isinstance(body, dict) or body.get("status") != "success" or "data" not in body:
        raise UpstoxMarketDataError("Upstox market-data response was unsuccessful")
    return body["data"]
