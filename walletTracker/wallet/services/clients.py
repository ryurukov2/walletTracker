"""Async clients for the external data providers.

All requests for one wallet share a single ``aiohttp.ClientSession`` and run
concurrently; each provider has a small rate limiter so we stay within the
free-tier limits instead of relying on retries.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

import aiohttp
from django.conf import settings
from django.core.cache import cache
from yarl import URL

logger = logging.getLogger(__name__)


class ApiError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class RateLimiter:
    """Async limiter that spaces calls at least ``interval`` seconds apart."""

    def __init__(self, calls_per_second: float):
        self.interval = 1 / calls_per_second
        self._lock = asyncio.Lock()
        self._next_slot = 0.0

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            wait = self._next_slot - now
            self._next_slot = max(now, self._next_slot) + self.interval
        if wait > 0:
            await asyncio.sleep(wait)


async def get_json(
    session: aiohttp.ClientSession,
    url: str,
    params: dict | None = None,
    limiter: RateLimiter | None = None,
    retries: int = 3,
):
    """GET ``url`` and decode JSON, retrying with backoff on rate limits and server errors."""
    host = URL(url).host
    for attempt in range(retries + 1):
        retry_after = None
        try:
            if limiter:
                await limiter.wait()
            async with session.get(url, params=params) as resp:
                if resp.status == 404:
                    return None
                if resp.status == 429 or resp.status >= 500:
                    retry_after = resp.headers.get("Retry-After")
                    raise ApiError(f"HTTP {resp.status}")
                if resp.status >= 400:  # other client errors won't succeed on retry
                    raise ApiError(f"{host}: HTTP {resp.status}", status=resp.status)
                return await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ApiError) as exc:
            if isinstance(exc, ApiError) and exc.status:
                raise
            if attempt == retries:
                raise ApiError(f"{host} request failed: {exc}") from exc
            delay = float(retry_after) if retry_after and retry_after.isdigit() else 2 ** (attempt + 1)
            logger.warning("%s: %s, retrying in %ss", host, exc, delay)
            await asyncio.sleep(delay)


def cache_key(prefix: str, params: dict) -> str:
    """Stable cache key from request params (hashed so it is always a valid key)."""
    raw = json.dumps(params, sort_keys=True, default=str)
    return f"api:{prefix}:{hashlib.sha256(raw.encode()).hexdigest()}"


async def cache_get(key: str):
    if settings.API_CACHE_SECONDS <= 0:
        return None
    return await cache.aget(key)


async def cache_set(key: str, value) -> None:
    """Only ever called with successful responses; errors are never cached."""
    if settings.API_CACHE_SECONDS > 0 and value is not None:
        await cache.aset(key, value, settings.API_CACHE_SECONDS)


def to_decimal(value) -> Decimal | None:
    try:
        return Decimal(str(value)) if value not in (None, "") else None
    except InvalidOperation:
        return None


class EtherscanClient:
    """Etherscan API V2 (the V1 endpoints were retired in 2025)."""

    URL = "https://api.etherscan.io/v2/api"
    PAGE_SIZE = 1000  # free-tier maximum
    MAX_PAGES = 10  # per list; keeps very active wallets (exchanges, bots) bounded

    def __init__(self, session: aiohttp.ClientSession, api_key: str, chain_id: int = 1, bypass_cache: bool = False):
        if not api_key:
            raise ApiError("ETHERSCAN_API_KEY is not configured")
        self.session = session
        self.api_key = api_key
        self.chain_id = chain_id
        self._limiter = RateLimiter(calls_per_second=4)  # free tier: 5/s
        self.truncated = False
        # User-forced refreshes skip cached reads but still store the fresh results.
        self.bypass_cache = bypass_cache

    async def _call(self, action: str, address: str, **extra):
        params = {
            "chainid": self.chain_id,
            "module": "account",
            "action": action,
            "address": address,
            "apikey": self.api_key,
            **extra,
        }
        public = {k: v for k, v in params.items() if k != "apikey"}
        key = cache_key("etherscan", {**public, "address": str(address).lower()})
        live = extra.get("tag") == "latest"  # current balance: never cached
        if not live and not self.bypass_cache:
            cached = await cache_get(key)
            if cached is not None:
                return cached
        result = await self._fetch(action, params)
        if not live:
            await cache_set(key, result)
        return result

    async def _fetch(self, action: str, params: dict):
        for attempt in range(3):
            data = await get_json(self.session, self.URL, params, self._limiter)
            if not data:
                raise ApiError(f"Empty response from Etherscan for {action}")
            if data.get("status") == "1":
                return data["result"]
            message = str(data.get("result") or data.get("message"))
            if data.get("message", "").startswith("No transactions found"):
                return []
            if "rate limit" in message.lower() and attempt < 2:
                await asyncio.sleep(1)
                continue
            raise ApiError(f"Etherscan {action}: {message}")
        raise ApiError(f"Etherscan {action}: rate limited")

    async def _page(self, action: str, address: str, start_block: int) -> list[dict]:
        return await self._call(action, address, startblock=start_block, page=1, offset=self.PAGE_SIZE, sort="asc")

    async def eth_balance(self, address: str) -> Decimal:
        """Current ETH balance in ether (also covers staking withdrawals, rewards, etc.)."""
        wei = await self._call("balance", address, tag="latest")
        return Decimal(int(wei)).scaleb(-18)

    async def account_list(self, action: str, address: str) -> list[dict]:
        """Fetch a full account list, walking forward by block number.

        Etherscan caps page * offset at 10k rows, so instead of page numbers we
        restart each query from the last block seen and drop that block's rows from
        the previous page (they are re-fetched in full by the next query).
        """
        rows: list[dict] = []
        start_block = 0
        for _ in range(self.MAX_PAGES):
            page = await self._page(action, address, start_block)
            if len(page) < self.PAGE_SIZE:
                return rows + page
            last_block = int(page[-1]["blockNumber"])
            complete = [r for r in page if int(r["blockNumber"]) < last_block]
            if not complete:  # >1000 rows in one block: accept them and move on
                complete, last_block = page, last_block + 1
            rows.extend(complete)
            start_block = last_block
        self.truncated = True
        logger.warning("%s for %s truncated after %s rows", action, address, len(rows))
        return rows

    async def full_history(self, address: str) -> tuple[list[dict], list[dict], list[dict]]:
        normal, internal, tokens = await asyncio.gather(
            self.account_list("txlist", address),
            self.account_list("txlistinternal", address),
            self.account_list("tokentx", address),
        )
        return normal, internal, tokens


@dataclass
class TokenMarketData:
    price_usd: Decimal | None
    image_url: str


@dataclass
class MarketLookup:
    found: dict[str, TokenMarketData] = field(default_factory=dict)
    failed: set[str] = field(default_factory=set)  # lookups that errored (unknown, not "unlisted")


class GeckoTerminalClient:
    """Current on-chain token prices and logos (no API key required)."""

    URL = "https://api.geckoterminal.com/api/v2/networks/eth/tokens/multi/"
    BATCH_SIZE = 30

    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self._limiter = RateLimiter(calls_per_second=0.4)  # public tier is ~30/min, shared per IP

    async def _batch(self, contracts: list[str], lookup: MarketLookup) -> None:
        key = cache_key("gecko", {"contracts": sorted(c.lower() for c in contracts)})
        data = await cache_get(key)
        if data is None:
            try:
                data = await get_json(self.session, self.URL + ",".join(contracts), limiter=self._limiter)
            except ApiError as exc:
                logger.warning("GeckoTerminal batch failed: %s", exc)
                lookup.failed.update(contracts)
                return
            if isinstance(data, dict) and "data" in data:
                await cache_set(key, data)
        for item in (data or {}).get("data", []):
            attrs = item["attributes"]
            image = attrs.get("image_url") or ""
            lookup.found[attrs["address"].lower()] = TokenMarketData(
                price_usd=to_decimal(attrs.get("price_usd")),
                image_url="" if image == "missing.png" else image,
            )

    async def market_data(self, contracts: list[str]) -> MarketLookup:
        """Look up tokens by contract. Tokens GeckoTerminal doesn't list are simply absent."""
        lookup = MarketLookup()
        batches = [contracts[i : i + self.BATCH_SIZE] for i in range(0, len(contracts), self.BATCH_SIZE)]
        await asyncio.gather(*(self._batch(b, lookup) for b in batches))
        return lookup


class BinanceClient:
    """Historical ETH/USD(T) candles from Binance's public market data (no API key).

    ETHUSDT history starts in August 2017; earlier trades are priced at the first candle.
    api.binance.com is geo-blocked in some regions (HTTP 451), in which case we fall
    back to the slower but unrestricted data-api.binance.vision mirror.
    """

    URLS = ["https://api.binance.com/api/v3/klines", "https://data-api.binance.vision/api/v3/klines"]
    MAX_POINTS = 1000  # per request
    MAX_HOURLY_REQUESTS = 10  # beyond ~14 months of history fall back to daily candles

    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self._limiter = RateLimiter(calls_per_second=10)

    async def _candles(self, interval: str, start_ts: int) -> list[list]:
        params = {"symbol": "ETHUSDT", "interval": interval, "startTime": start_ts * 1000, "limit": self.MAX_POINTS}
        key = cache_key("binance", params)
        cached = await cache_get(key)
        if cached is not None:
            return cached
        while True:
            url = self.URLS[0]
            try:
                data = await get_json(self.session, url, params, self._limiter)
                break
            except ApiError as exc:
                if exc.status not in (403, 451) or url == self.URLS[-1]:
                    raise
                if self.URLS[0] == url:  # another request may have switched already
                    logger.info("Binance blocked here (HTTP %s), using the public mirror", exc.status)
                    self.URLS = self.URLS[1:]
        if not isinstance(data, list):
            raise ApiError(f"Binance klines: unexpected response {str(data)[:200]}")
        await cache_set(key, data)
        return data

    async def eth_usd_history(self, start_ts: int, end_ts: int) -> dict[int, Decimal]:
        """Return {unix_ts: mid-price} covering [start_ts, end_ts]."""
        interval, step = "1h", 3600
        requests = math.ceil((end_ts - start_ts + step) / (self.MAX_POINTS * step))
        if requests > self.MAX_HOURLY_REQUESTS:
            interval, step = "1d", 86400
            requests = math.ceil((end_ts - start_ts + step) / (self.MAX_POINTS * step))

        first = start_ts - step  # include the candle just before the first trade
        window = self.MAX_POINTS * step
        pages = await asyncio.gather(*(self._candles(interval, first + i * window) for i in range(requests)))
        # kline = [open_time_ms, open, high, low, close, ...]; use the candle's mid-point
        return {
            kline[0] // 1000 + step // 2: (Decimal(kline[1]) + Decimal(kline[4])) / 2
            for page in pages
            for kline in page
        }
