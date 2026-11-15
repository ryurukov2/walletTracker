"""Trade detection and average-cost profit/loss calculation. Pure functions only."""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from decimal import Decimal

from .parsing import ETH, ParsedTransaction

WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"

# Assets we can price a trade against. Stablecoins take priority over ETH, so an
# ETH -> USDC swap is treated as "sold ETH" rather than "bought USDC".
QUOTE_ASSETS: dict[str, tuple[str, int]] = {
    "0xdac17f958d2ee523a2206206994597c13d831ec7": ("USDT", 2),
    "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48": ("USDC", 2),
    "0x6b175474e89094c44da98b954eedeac495271d0f": ("DAI", 2),
    ETH: ("ETH", 1),
    WETH: ("WETH", 1),
}
ETH_QUOTES = {ETH, WETH}


@dataclass
class Trade:
    tx_hash: str
    timestamp: int
    token: str
    amount: Decimal
    is_buy: bool
    quote: str
    quote_amount: Decimal
    value_usd: Decimal | None = None

    @property
    def quote_symbol(self) -> str:
        return QUOTE_ASSETS[self.quote][0]

    @property
    def price_usd(self) -> Decimal | None:
        return self.value_usd / self.amount if self.value_usd is not None else None


def detect_trade(tx: ParsedTransaction) -> Trade | None:
    """Return a Trade if ``tx`` is a simple one-token-for-one-quote-asset swap."""
    if tx.is_error or len(tx.sent) != 1 or len(tx.received) != 1:
        return None
    (sent, sent_amount), = tx.sent.items()
    (received, received_amount), = tx.received.items()
    sent_rank = QUOTE_ASSETS.get(sent, ("", 0))[1]
    received_rank = QUOTE_ASSETS.get(received, ("", 0))[1]
    if sent_rank == received_rank:
        return None  # token<->token or stable<->stable: no reliable USD reference
    if sent_rank > received_rank:
        return Trade(tx.hash, tx.timestamp, received, received_amount, True, sent, sent_amount)
    return Trade(tx.hash, tx.timestamp, sent, sent_amount, False, received, received_amount)


class PriceHistory:
    """Nearest-timestamp lookup over a series of (unix_ts, price) points."""

    def __init__(self, points: dict[int, Decimal]):
        self._timestamps = sorted(points)
        self._prices = points

    def __bool__(self):
        return bool(self._timestamps)

    def at(self, timestamp: int) -> Decimal | None:
        if not self._timestamps:
            return None
        ts = self._timestamps
        pos = bisect_left(ts, timestamp)
        candidates = ts[max(pos - 1, 0) : pos + 1]
        nearest = min(candidates, key=lambda t: abs(t - timestamp))
        return self._prices[nearest]


def price_trades(trades: list[Trade], eth_prices: PriceHistory) -> None:
    """Fill in ``value_usd`` on each trade from its quote asset."""
    for trade in trades:
        if trade.quote in ETH_QUOTES:
            eth_usd = eth_prices.at(trade.timestamp)
            trade.value_usd = trade.quote_amount * eth_usd if eth_usd is not None else None
        else:
            trade.value_usd = trade.quote_amount


@dataclass
class Position:
    bought: Decimal = Decimal(0)
    sold: Decimal = Decimal(0)
    spent_usd: Decimal = Decimal(0)
    received_usd: Decimal = Decimal(0)
    held: Decimal = Decimal(0)  # quantity acquired through tracked trades still held
    cost_basis: Decimal = Decimal(0)  # USD cost of ``held``
    realized_pnl: Decimal = Decimal(0)

    @property
    def avg_buy_price(self) -> Decimal | None:
        return self.spent_usd / self.bought if self.bought else None

    def apply(self, trade: Trade) -> None:
        value = trade.value_usd
        if trade.is_buy:
            self.bought += trade.amount
            self.spent_usd += value
            self.held += trade.amount
            self.cost_basis += value
            return
        self.sold += trade.amount
        self.received_usd += value
        # Tokens sold beyond what we saw being bought (airdrops, transfers in)
        # are treated as having a zero cost basis.
        matched = min(trade.amount, self.held)
        matched_cost = self.cost_basis * matched / self.held if self.held else Decimal(0)
        self.held -= matched
        self.cost_basis -= matched_cost
        self.realized_pnl += value - matched_cost

    def unrealized_pnl(self, balance: Decimal, price_usd: Decimal | None) -> Decimal:
        """Mark the remaining tracked position to market.

        If tokens were transferred out, only the part still in the wallet counts.
        """
        if not price_usd or self.held <= 0:
            return Decimal(0)
        quantity = min(self.held, max(balance, Decimal(0)))
        remaining_cost = self.cost_basis * quantity / self.held
        return quantity * price_usd - remaining_cost


def build_positions(trades: list[Trade]) -> dict[str, Position]:
    """Replay priced trades (oldest first) into per-token positions."""
    positions: dict[str, Position] = {}
    for trade in trades:
        if trade.value_usd is None:
            continue
        positions.setdefault(trade.token, Position()).apply(trade)
    return positions
