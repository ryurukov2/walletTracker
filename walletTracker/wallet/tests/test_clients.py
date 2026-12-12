import asyncio
from decimal import Decimal
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase

from ..services import clients
from ..services.clients import ApiError, BinanceClient, EtherscanClient, GeckoTerminalClient


def run(coro):
    return asyncio.run(coro)


def rows(*blocks):
    return [{"hash": f"0x{i}", "blockNumber": str(b)} for i, b in enumerate(blocks)]


class EtherscanPaginationTests(SimpleTestCase):
    def test_walks_forward_by_block_without_duplicates(self):
        client = EtherscanClient(session=None, api_key="key")
        client.PAGE_SIZE = 4
        pages = {
            0: rows(1, 2, 3, 3),     # full page: block 3 may continue on the next page
            3: rows(3, 3, 3, 4),     # re-fetched from block 3
            4: rows(4, 5),           # short page: done
        }
        calls = []

        async def fake_page(action, address, start_block):
            calls.append(start_block)
            return pages[start_block]

        with mock.patch.object(client, "_page", side_effect=fake_page):
            result = run(client.account_list("txlist", "0xabc"))

        self.assertEqual(calls, [0, 3, 4])
        self.assertEqual([r["blockNumber"] for r in result], ["1", "2", "3", "3", "3", "4", "5"])
        self.assertFalse(client.truncated)

    def test_marks_truncated_after_max_pages(self):
        client = EtherscanClient(session=None, api_key="key")
        client.PAGE_SIZE, client.MAX_PAGES = 2, 3

        async def fake_page(action, address, start_block):
            return rows(start_block, start_block + 1)

        with mock.patch.object(client, "_page", side_effect=fake_page):
            run(client.account_list("tokentx", "0xabc"))
        self.assertTrue(client.truncated)

    def test_missing_api_key_fails_fast(self):
        with self.assertRaises(ApiError):
            EtherscanClient(session=None, api_key="")


class MarketDataTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def test_failed_batches_are_reported_not_dropped(self):
        token = "0x" + "a" * 40

        async def fake_get_json(session, url, params=None, limiter=None):
            if "bbbb" in url:
                raise ApiError("HTTP 429")
            return {"data": [{"attributes": {"address": token.upper().replace("0X", "0x"),
                                             "price_usd": "1.5", "image_url": "missing.png"}}]}

        client = GeckoTerminalClient(session=None)
        client.BATCH_SIZE = 1
        client._limiter = None
        with mock.patch.object(clients, "get_json", side_effect=fake_get_json):
            lookup = run(client.market_data([token, "0x" + "b" * 40]))

        self.assertEqual(str(lookup.found[token].price_usd), "1.5")
        self.assertEqual(lookup.found[token].image_url, "")
        self.assertEqual(lookup.failed, {"0x" + "b" * 40})


class BinanceFallbackTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def test_falls_back_to_mirror_when_geo_blocked(self):
        urls = []

        async def fake_get_json(session, url, params=None, limiter=None):
            urls.append(url)
            if "api.binance.com" in url:
                raise ApiError("HTTP 451", status=451)
            return [[3_600_000, "100", "0", "0", "200"]]

        with mock.patch.object(clients, "get_json", side_effect=fake_get_json):
            prices = run(BinanceClient(session=None).eth_usd_history(3600, 3600))

        self.assertIn("binance.vision", urls[-1])
        self.assertEqual(prices, {3600 + 1800: 150})


class ResponseCacheTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def test_etherscan_success_is_cached_per_address(self):
        calls = []

        async def fake_get_json(session, url, params=None, limiter=None):
            calls.append(params)
            return {"status": "1", "message": "OK", "result": [{"hash": "0x1"}]}

        client = EtherscanClient(session=None, api_key="key")
        with mock.patch.object(clients, "get_json", side_effect=fake_get_json):
            first = run(client._page("txlist", "0xABC", 0))
            second = run(client._page("txlist", "0xabc", 0))
            run(client._page("txlist", "0xdef", 0))
        self.assertEqual(first, second)
        self.assertEqual(len(calls), 2)  # same address (any case) hits the cache

    def test_forced_refresh_bypasses_cache_but_stores_result(self):
        calls = []

        async def fake_get_json(session, url, params=None, limiter=None):
            calls.append(params)
            return {"status": "1", "message": "OK", "result": [{"hash": f"0x{len(calls)}"}]}

        with mock.patch.object(clients, "get_json", side_effect=fake_get_json):
            run(EtherscanClient(session=None, api_key="key")._page("txlist", "0xabc", 0))
            forced = run(EtherscanClient(session=None, api_key="key", bypass_cache=True)._page("txlist", "0xabc", 0))
            later = run(EtherscanClient(session=None, api_key="key")._page("txlist", "0xabc", 0))
        self.assertEqual(len(calls), 2)
        self.assertEqual(forced, later)  # fresh result was written back

    def test_latest_balance_is_never_cached(self):
        calls = []

        async def fake_get_json(session, url, params=None, limiter=None):
            calls.append(params)
            return {"status": "1", "message": "OK", "result": "10"}

        client = EtherscanClient(session=None, api_key="key")
        with mock.patch.object(clients, "get_json", side_effect=fake_get_json):
            run(client.eth_balance("0xabc"))
            run(client.eth_balance("0xabc"))
        self.assertEqual(len(calls), 2)

    def test_etherscan_errors_are_not_cached(self):
        responses = [{"status": "0", "message": "NOTOK", "result": "Invalid API Key"},
                     {"status": "1", "message": "OK", "result": "10"}]

        async def fake_get_json(session, url, params=None, limiter=None):
            return responses.pop(0)

        client = EtherscanClient(session=None, api_key="key")
        with mock.patch.object(clients, "get_json", side_effect=fake_get_json):
            with self.assertRaises(ApiError):
                run(client.eth_balance("0xabc"))
            self.assertEqual(run(client.eth_balance("0xabc")), Decimal("1E-17"))
        self.assertEqual(responses, [])

    def test_price_lookup_cached_and_failures_retried(self):
        token = "0x" + "a" * 40
        calls = []

        async def fake_get_json(session, url, params=None, limiter=None):
            calls.append(url)
            if len(calls) == 1:
                raise ApiError("HTTP 429")
            return {"data": [{"attributes": {"address": token, "price_usd": "2", "image_url": ""}}]}

        client = GeckoTerminalClient(session=None)
        client._limiter = None
        with mock.patch.object(clients, "get_json", side_effect=fake_get_json):
            self.assertEqual(run(client.market_data([token])).failed, {token})
            run(client.market_data([token]))
            lookup = run(client.market_data([token]))
        self.assertEqual(len(calls), 2)
        self.assertEqual(str(lookup.found[token].price_usd), "2")

    def test_binance_candles_cached(self):
        calls = []

        async def fake_get_json(session, url, params=None, limiter=None):
            calls.append(url)
            return [[3_600_000, "100", "0", "0", "200"]]

        with mock.patch.object(clients, "get_json", side_effect=fake_get_json):
            run(BinanceClient(session=None).eth_usd_history(3600, 3600))
            run(BinanceClient(session=None).eth_usd_history(3600, 3600))
        self.assertEqual(len(calls), 1)
