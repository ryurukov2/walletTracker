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


WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"


class TradeEdgeTests(SimpleTestCase):
    def test_failed_tx_is_not_a_trade(self):
        t = tx(sent={ETH: D(1)}, received={TOKEN: D(1)})
        t.is_error = True
        self.assertIsNone(detect_trade(t))

    def test_eth_weth_wrap_is_not_a_trade(self):
        self.assertIsNone(detect_trade(tx(sent={ETH: D(1)}, received={WETH: D(1)})))

    def test_stable_to_stable_is_not_a_trade(self):
        usdt = "0xdac17f958d2ee523a2206206994597c13d831ec7"
        self.assertIsNone(detect_trade(tx(sent={USDC: D(1)}, received={usdt: D(1)})))

    def test_sell_for_weth_uses_eth_price(self):
        t = detect_trade(tx(sent={TOKEN: D(10)}, received={WETH: D(2)}, ts=100))
        self.assertFalse(t.is_buy)
        price_trades([t], PriceHistory({100: D(1500)}))
        self.assertEqual(t.value_usd, D(3000))

    def test_eth_trade_without_prices_stays_unpriced(self):
        t = Trade("0x1", 1, TOKEN, D(1), True, ETH, D(1))
        price_trades([t], PriceHistory({}))
        self.assertIsNone(t.value_usd)
        self.assertIsNone(t.price_usd)


class PriceHistoryEdgeTests(SimpleTestCase):
    def test_exact_candle_boundaries(self):
        history = PriceHistory({100: D(1), 200: D(2)})
        self.assertEqual(history.at(100), D(1))
        self.assertEqual(history.at(200), D(2))
        self.assertEqual(history.at(201), D(2))

    def test_midpoint_picks_earlier_candle(self):
        self.assertEqual(PriceHistory({100: D(1), 200: D(2)}).at(150), D(1))

    def test_single_point_and_truthiness(self):
        history = PriceHistory({50: D(7)})
        self.assertTrue(history)
        self.assertFalse(PriceHistory({}))
        self.assertEqual(history.at(0), D(7))
        self.assertEqual(history.at(10**9), D(7))


class PositionEdgeTests(SimpleTestCase):
    def test_multiple_partial_sells_keep_average_cost(self):
        p = build_positions([
            trade(True, 100, 200, ts=1),   # avg $2
            trade(False, 30, 90, ts=2),    # +30
            trade(False, 30, 30, ts=3),    # -30
            trade(False, 40, 160, ts=4),   # +80
        ])[TOKEN]
        self.assertEqual(p.realized_pnl, D(80))
        self.assertEqual((p.held, p.cost_basis), (0, 0))
        self.assertEqual(p.unrealized_pnl(balance=D(0), price_usd=D(10)), 0)

    def test_sell_without_any_buy_is_all_profit(self):
        p = build_positions([trade(False, 5, 50)])[TOKEN]
        self.assertEqual(p.realized_pnl, D(50))
        self.assertIsNone(p.avg_buy_price)

    def test_rebuy_after_full_exit_starts_fresh_basis(self):
        p = build_positions([
            trade(True, 10, 10, ts=1), trade(False, 10, 20, ts=2), trade(True, 10, 50, ts=3),
        ])[TOKEN]
        self.assertEqual(p.realized_pnl, D(10))
        self.assertEqual(p.cost_basis, D(50))
        self.assertEqual(p.unrealized_pnl(balance=D(10), price_usd=D(6)), D(10))

    def test_oversell_then_buy_has_full_basis(self):
        p = build_positions([
            trade(True, 10, 10, ts=1), trade(False, 30, 60, ts=2), trade(True, 5, 20, ts=3),
        ])[TOKEN]
        self.assertEqual((p.held, p.cost_basis), (D(5), D(20)))

    def test_unrealized_ignores_extra_balance_and_negative_balance(self):
        p = build_positions([trade(True, 10, 10)])[TOKEN]
        self.assertEqual(p.unrealized_pnl(balance=D(1000), price_usd=D(2)), D(10))
        self.assertEqual(p.unrealized_pnl(balance=D(-5), price_usd=D(2)), D(0))
        self.assertEqual(p.unrealized_pnl(balance=D(10), price_usd=None), D(0))

    def test_positions_are_per_token(self):
        other = Trade("0x9", 9, ETH, D(1), False, USDC, D(3000), value_usd=D(3000))
        positions = build_positions([trade(True, 1, 1), other])
        self.assertEqual(set(positions), {TOKEN, ETH})
        self.assertEqual(positions[ETH].realized_pnl, D(3000))
