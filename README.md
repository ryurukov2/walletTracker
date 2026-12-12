# Wallet Tracker

A Django web app that analyses any Ethereum wallet from on-chain data: current token holdings, a categorised transaction history, and **cost-basis profit & loss** for every token the wallet has traded.

Paste an address and the app pulls the wallet's full history, detects swaps, prices each trade at the historical ETH rate from the time it happened, and rolls everything up into realized and unrealized P/L.

## Features

- **Holdings**: balances, live prices, logos and USD value for every token, sortable, with a "hide dust" filter.
- **Trade detection**: one-for-one swaps against ETH, WETH, USDC, USDT or DAI are recognised and priced in USD.
- **Average-cost P/L**: realized P/L on sells, unrealized P/L on what's still held, plus totals per wallet.
- **CSV export**: download holdings with average cost, price, value and realized/unrealized P/L (text cells are guarded against spreadsheet formula injection).
- **Spam filtering**: airdropped phishing tokens (unlisted on any DEX, or with URLs in their name) are excluded from balances, P/L and activity.
- **Background refresh**: the first visit computes in the background while the page polls a status endpoint. Later visits render cached data instantly and refresh it if stale.
- **Clear page states**: a loading indicator while the first analysis runs, friendly messages for invalid addresses, empty wallets and provider failures or rate limits (with a retry button).
- **API response cache**: successful Etherscan, GeckoTerminal and Binance responses are cached for a few minutes (`API_CACHE_SECONDS`, default 300, `0` disables) using Django's cache (in-process by default; set `CACHE_BACKEND`/`CACHE_LOCATION` for a shared one). Errors and the current ETH balance are never cached, and the Refresh / Try again buttons always fetch fresh data.

## How it works

```
               ┌────────────── async (aiohttp, one shared session) ──────────────┐
 address ──▶   │ Etherscan V2: txlist + txlistinternal + tokentx + balance       │
               │        │ parse_history()  (pure)                                │
               │        ▼                                                        │
               │ detect_trade()  ──▶  GeckoTerminal (current prices/logos)       │
               │                 └─▶  Binance klines (historical ETH/USD)        │
               └─────────────────────────────────────────────────────────────────┘
                        │ build_report()  (pure: positions, average-cost P/L)
                        ▼
                  save_report()  (single DB transaction)  ──▶  server-rendered pages
```

| Module | Responsibility |
| --- | --- |
| [`services/clients.py`](walletTracker/wallet/services/clients.py) | Async API clients with per-provider rate limiting, retries, Etherscan block-cursor pagination and a Binance geo-block fallback |
| [`services/parsing.py`](walletTracker/wallet/services/parsing.py) | Merges the three Etherscan lists into per-transaction net token movements, gas fees and balances |
| [`services/pnl.py`](walletTracker/wallet/services/pnl.py) | Trade detection, historical price lookup and average-cost position accounting |
| [`services/pipeline.py`](walletTracker/wallet/services/pipeline.py) | Orchestrates fetch, analysis and persistence |
| [`services/jobs.py`](walletTracker/wallet/services/jobs.py) | De-duplicated background refresh threads |

Parsing and P/L are pure functions with no I/O, so they are unit-tested directly. The API clients are tested with mocked responses.

### P/L methodology

- **Buy**: adds the tokens and their USD cost to the position.
- **Sell**: realized P/L = proceeds − average cost of the tokens sold. Tokens sold beyond what the wallet was seen buying (airdrops, transfers in) have a zero cost basis.
- **Unrealized**: current value of the tracked position still in the wallet − its remaining cost. Tokens transferred out leave the position rather than counting as a loss.
- ETH-quoted trades use the hourly ETH/USD price nearest to the trade (daily candles for very long histories).

## Running locally

Requires Python 3.11+ and a free [Etherscan API key](https://etherscan.io/myapikey).

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # then set ETHERSCAN_API_KEY
python manage.py migrate
python manage.py runserver
```

Run the tests:

```bash
python manage.py test
```

## Limitations

- Ethereum mainnet only. Multi-hop or token-for-token swaps without a quote asset aren't priced.
- Etherscan's free tier returns at most about 10,000 rows per list here, so very active wallets are flagged as having incomplete history.
- At most 150 tokens per wallet are priced (GeckoTerminal's public rate limit), with traded and actively used tokens first.
- Background jobs run in-process threads, which fits a single-instance deployment. A multi-worker deployment should move them to a task queue such as Celery or RQ.
