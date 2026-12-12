"""End-to-end wallet analysis: fetch (async I/O) -> analyse (pure) -> persist (DB)."""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

import aiohttp
from django.conf import settings
from django.db import transaction as db_transaction
from django.utils import timezone as dj_timezone

from ..models import Holding, Token, Trade as TradeModel, Transaction, Wallet
from .clients import BinanceClient, EtherscanClient, GeckoTerminalClient, TokenMarketData
from .parsing import ETH, ETHER, ParsedHistory, TokenInfo, parse_history
from .pnl import ETH_QUOTES, WETH, Position, PriceHistory, Trade, build_positions, detect_trade, price_trades

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=60)
CENT = Decimal("0.01")


# Airdropped phishing tokens usually advertise a URL or "claim" call to action in their name.
SPAM_NAME = re.compile(r"https?:|www\.|\.(com|org|io|net|xyz|app|site|finance)\b|claim|visit|voucher|airdrop", re.I)


def looks_like_spam(token: TokenInfo) -> bool:
    return bool(SPAM_NAME.search(f"{token.name} {token.symbol}"))


MAX_PRICE_LOOKUPS = 150  # GeckoTerminal's public tier allows ~30 calls (x30 tokens) per minute


def tokens_to_price(history: ParsedHistory, trades: list[Trade], spam: set[str]) -> list[str]:
    """Pick which tokens to look up prices for, most relevant first.

    Only tokens still held or actually traded matter. Whale wallets can hold
    thousands of airdropped tokens, so the list is capped, preferring tokens the
    wallet traded or actively sent (a strong signal it is a real holding).
    Native ETH has no contract and is priced via WETH.
    """
    traded = {t.token for t in trades}
    activity: Counter[str] = Counter()
    sent_by_wallet: set[str] = set()
    for tx in history.transactions:
        activity.update(tx.sent.keys() | tx.received.keys())
        sent_by_wallet.update(tx.sent)
    candidates = ({c for c, bal in history.balances.items() if bal > 0} | traded) - spam - {ETH, WETH}
    ranked = sorted(candidates, key=lambda c: (c not in traded, c not in sent_by_wallet, -activity[c], c))
    return [WETH, *ranked[: MAX_PRICE_LOOKUPS - 1]]


@dataclass
class WalletSnapshot:
    """Everything fetched from the outside world for one wallet."""

    history: ParsedHistory
    trades: list[Trade]
    market: dict[str, TokenMarketData]
    eth_prices: PriceHistory
    suspicious: set[str] = field(default_factory=set)
    truncated: bool = False


async def fetch_snapshot(
    address: str, known_spam: frozenset[str] = frozenset(), bypass_cache: bool = False
) -> WalletSnapshot:
    async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT) as session:
        etherscan = EtherscanClient(session, settings.ETHERSCAN_API_KEY, bypass_cache=bypass_cache)
        (normal, internal, token_txs), eth_balance = await asyncio.gather(
            etherscan.full_history(address), etherscan.eth_balance(address)
        )

        history = parse_history(address, normal, internal, token_txs)
        # Replaying transactions can't see every ETH movement (e.g. beacon-chain
        # withdrawals), so trust the node for the current ETH balance.
        history.balances[ETH] = eth_balance
        if eth_balance:
            history.tokens.setdefault(ETH, ETHER)
        trades = [t for t in map(detect_trade, history.transactions) if t]

        spam = {c for c, info in history.tokens.items() if c in known_spam or looks_like_spam(info)}
        to_price = tokens_to_price(history, trades, spam)
        eth_trade_times = [t.timestamp for t in trades if t.quote in ETH_QUOTES]

        async def eth_history() -> dict[int, Decimal]:
            if not eth_trade_times:
                return {}
            return await BinanceClient(session).eth_usd_history(min(eth_trade_times), max(eth_trade_times))

        lookup, eth_points = await asyncio.gather(GeckoTerminalClient(session).market_data(to_price), eth_history())

    market = lookup.found
    if WETH in market:
        market[ETH] = TokenMarketData(price_usd=market[WETH].price_usd, image_url="")
    # A token no DEX lists is almost always airdropped spam. Failed lookups stay "unknown".
    spam |= set(to_price) - set(market) - lookup.failed
    return WalletSnapshot(history, trades, market, PriceHistory(eth_points), spam, etherscan.truncated)


@dataclass
class HoldingReport:
    contract: str
    balance: Decimal
    price_usd: Decimal | None
    value_usd: Decimal
    position: Position
    unrealized_pnl: Decimal


@dataclass
class WalletReport:
    snapshot: WalletSnapshot
    suspicious: set[str]
    holdings: list[HoldingReport] = field(default_factory=list)

    def total(self, attr: str) -> Decimal:
        return sum((getattr(h, attr) for h in self.holdings), Decimal(0))

    def position_total(self, attr: str) -> Decimal:
        return sum((getattr(h.position, attr) for h in self.holdings), Decimal(0))


def build_report(snapshot: WalletSnapshot) -> WalletReport:
    """Combine balances, trades and prices into per-token P/L. Pure, no I/O."""
    suspicious = snapshot.suspicious
    price_trades(snapshot.trades, snapshot.eth_prices)
    positions = build_positions([t for t in snapshot.trades if t.token not in suspicious])

    report = WalletReport(snapshot=snapshot, suspicious=suspicious)
    contracts = (set(snapshot.history.balances) | set(positions)) - suspicious
    for contract in contracts:
        balance = snapshot.history.balances.get(contract, Decimal(0))
        price = snapshot.market[contract].price_usd if contract in snapshot.market else None
        position = positions.get(contract, Position())
        if balance <= 0 and not (position.bought or position.sold):
            continue  # fully exited, never traded: nothing interesting to show
        value = max(balance, Decimal(0)) * (price or 0)
        report.holdings.append(
            HoldingReport(contract, balance, price, value, position, position.unrealized_pnl(balance, price))
        )
    report.holdings.sort(key=lambda h: h.value_usd, reverse=True)
    return report


def _usd(value: Decimal | None) -> Decimal:
    return (value or Decimal(0)).quantize(CENT)


def _dt(timestamp: int) -> datetime:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc)


@db_transaction.atomic
def save_report(wallet: Wallet, report: WalletReport) -> None:
    """Replace the wallet's stored data with a freshly computed report."""
    snapshot = report.snapshot
    now = dj_timezone.now()

    tokens: dict[str, Token] = {}
    for contract, info in snapshot.history.tokens.items():
        market = snapshot.market.get(contract)
        defaults = {
            "name": info.name,
            "symbol": info.symbol,
            "decimals": info.decimals,
            "is_suspicious": contract in report.suspicious,
        }
        if market:
            defaults.update(price_usd=market.price_usd, price_updated_at=now)
            if market.image_url:
                defaults["image_url"] = market.image_url
        tokens[contract], _ = Token.objects.update_or_create(contract=contract, defaults=defaults)

    wallet.transactions.all().delete()
    wallet.holdings.all().delete()

    def first(movements: dict[str, Decimal]) -> tuple[Token | None, Decimal | None]:
        if not movements:
            return None, None
        contract, amount = next(iter(movements.items()))
        return tokens[contract], amount

    stored = {}
    for tx in snapshot.history.transactions:
        sent_token, sent_amount = first(tx.sent)
        received_token, received_amount = first(tx.received)
        stored[tx.hash] = Transaction(
            wallet=wallet,
            hash=tx.hash,
            block=tx.block,
            timestamp=_dt(tx.timestamp),
            is_error=tx.is_error,
            kind=tx.kind,
            sent_token=sent_token,
            sent_amount=sent_amount,
            received_token=received_token,
            received_amount=received_amount,
            fee_eth=tx.fee_eth,
        )
    Transaction.objects.bulk_create(stored.values(), batch_size=500)

    TradeModel.objects.bulk_create(
        [
            TradeModel(
                transaction=stored[t.tx_hash],
                token=tokens[t.token],
                amount=t.amount,
                is_buy=t.is_buy,
                quote_symbol=t.quote_symbol,
                price_usd=t.price_usd,
                value_usd=_usd(t.value_usd),
            )
            for t in snapshot.trades
            if t.value_usd is not None and t.token not in report.suspicious
        ],
        batch_size=500,
    )

    Holding.objects.bulk_create(
        [
            Holding(
                wallet=wallet,
                token=tokens[h.contract],
                balance=h.balance,
                value_usd=_usd(h.value_usd),
                bought_amount=h.position.bought,
                sold_amount=h.position.sold,
                spent_usd=_usd(h.position.spent_usd),
                received_usd=_usd(h.position.received_usd),
                avg_buy_price_usd=h.position.avg_buy_price,
                realized_pnl_usd=_usd(h.position.realized_pnl),
                unrealized_pnl_usd=_usd(h.unrealized_pnl),
            )
            for h in report.holdings
        ]
    )

    wallet.balance_usd = _usd(report.total("value_usd"))
    wallet.unrealized_pnl_usd = _usd(report.total("unrealized_pnl"))
    wallet.spent_usd = _usd(report.position_total("spent_usd"))
    wallet.received_usd = _usd(report.position_total("received_usd"))
    wallet.realized_pnl_usd = _usd(report.position_total("realized_pnl"))
    wallet.truncated_history = snapshot.truncated
    wallet.status = Wallet.Status.READY
    wallet.error_message = ""
    wallet.last_refreshed = now
    wallet.save()


def refresh_wallet(wallet: Wallet, force: bool = False) -> None:
    """Synchronous entry point: fetch, analyse and store one wallet."""
    known_spam = frozenset(Token.objects.filter(is_suspicious=True).values_list("contract", flat=True))
    snapshot = asyncio.run(fetch_snapshot(wallet.address, known_spam, bypass_cache=force))
    save_report(wallet, build_report(snapshot))
