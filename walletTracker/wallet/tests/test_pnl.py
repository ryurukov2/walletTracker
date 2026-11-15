from decimal import Decimal

from django.test import SimpleTestCase

from ..services.parsing import ETH, ParsedTransaction
from ..services.pnl import PriceHistory, Trade, build_positions, detect_trade, price_trades

USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
TOKEN = "0x4444444444444444444444444444444444444444"
D = Decimal


def tx(sent=None, received=None, ts=0):
    return ParsedTransaction(hash=f"0x{ts}", block=ts, timestamp=ts, sent=sent or {}, received=received or {})


def trade(is_buy, amount, value, ts=0):
    return Trade(f"0x{ts}", ts, TOKEN, D(amount), is_buy, USDC, D(value), value_usd=D(value))


class DetectTradeTests(SimpleTestCase):
    def test_buy_with_eth(self):
        t = detect_trade(tx(sent={ETH: D(1)}, received={TOKEN: D(100)}))
        self.assertTrue(t.is_buy)
        self.assertEqual((t.token, t.amount, t.quote, t.quote_amount), (TOKEN, D(100), ETH, D(1)))

    def test_sell_for_stablecoin(self):
        t = detect_trade(tx(sent={TOKEN: D(50)}, received={USDC: D(200)}))
        self.assertFalse(t.is_buy)
        self.assertEqual(t.quote_symbol, "USDC")

    def test_stablecoin_beats_eth_as_quote(self):
        t = detect_trade(tx(sent={ETH: D(1)}, received={USDC: D(3000)}))
        self.assertEqual((t.token, t.is_buy), (ETH, False))

    def test_non_trades_are_ignored(self):
        other = "0x5555555555555555555555555555555555555555"
        self.assertIsNone(detect_trade(tx(sent={TOKEN: D(1)}, received={other: D(1)})))
        self.assertIsNone(detect_trade(tx(received={TOKEN: D(1)})))
        self.assertIsNone(detect_trade(tx(sent={ETH: D(1), USDC: D(1)}, received={TOKEN: D(1)})))


class PricingTests(SimpleTestCase):
    def test_nearest_price_lookup(self):
        history = PriceHistory({100: D(1), 200: D(2), 300: D(3)})
        self.assertEqual(history.at(0), D(1))
        self.assertEqual(history.at(240), D(2))
        self.assertEqual(history.at(260), D(3))
        self.assertEqual(history.at(10_000), D(3))
        self.assertIsNone(PriceHistory({}).at(5))

    def test_eth_quoted_trades_use_historical_price(self):
        t = Trade("0x1", 150, TOKEN, D(10), True, ETH, D("0.5"))
        price_trades([t], PriceHistory({100: D(2000), 300: D(4000)}))
        self.assertEqual(t.value_usd, D(1000))
        self.assertEqual(t.price_usd, D(100))


class PositionTests(SimpleTestCase):
    def test_average_cost_realized_and_unrealized(self):
        positions = build_positions([
            trade(True, 100, 100, ts=1),   # buy 100 @ $1
            trade(True, 100, 300, ts=2),   # buy 100 @ $3 -> avg $2
            trade(False, 50, 200, ts=3),   # sell 50 @ $4 -> realized 200 - 50*2 = 100
        ])
        p = positions[TOKEN]
        self.assertEqual(p.realized_pnl, D(100))
        self.assertEqual(p.held, D(150))
        self.assertEqual(p.cost_basis, D(300))
        self.assertEqual(p.avg_buy_price, D(2))
        self.assertEqual(p.unrealized_pnl(balance=D(150), price_usd=D(5)), D(450))  # 750 - 300
        # identity: realized + unrealized == proceeds + market value - cost
        self.assertEqual(p.realized_pnl + p.unrealized_pnl(D(150), D(5)), D(200) + D(750) - D(400))

    def test_selling_more_than_bought_uses_zero_cost_basis(self):
        p = build_positions([trade(True, 10, 10, ts=1), trade(False, 30, 60, ts=2)])[TOKEN]
        self.assertEqual(p.realized_pnl, D(50))
        self.assertEqual(p.held, 0)

    def test_tokens_transferred_out_leave_the_position(self):
        p = build_positions([trade(True, 100, 100)])[TOKEN]
        self.assertEqual(p.unrealized_pnl(balance=D(25), price_usd=D(2)), D(25))  # 25*2 - 25

    def test_unpriced_trades_are_skipped(self):
        t = trade(True, 1, 1)
        t.value_usd = None
        self.assertEqual(build_positions([t]), {})
