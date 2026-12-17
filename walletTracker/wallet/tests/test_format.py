from decimal import Decimal

from django.test import SimpleTestCase

from ..templatetags.wallet_format import amount, pnl_class, price, short_address, usd


class FormatFilterTests(SimpleTestCase):
    def test_usd_edges(self):
        self.assertEqual(usd(Decimal("0.004")), "<$0.01")
        self.assertEqual(usd(Decimal("-0.004")), "-<$0.01")
        self.assertEqual(usd(Decimal("0")), "$0.00")
        self.assertEqual(usd(Decimal("0"), True), "$0.00")
        self.assertEqual(usd("not a number"), "—")
        self.assertEqual(usd(""), "—")

    def test_price_edges(self):
        self.assertEqual(price(Decimal("0")), "—")
        self.assertEqual(price(None), "—")
        self.assertEqual(price(Decimal("2500.5")), "$2,500.50")
        self.assertEqual(price(Decimal("0.5")), "$0.5000")

    def test_amount_suffixes_and_tiny(self):
        self.assertEqual(amount(Decimal("2500000000")), "2.50B")
        self.assertEqual(amount(Decimal("3e12")), "3.00T")
        self.assertEqual(amount(Decimal("-1500000")), "-1.50M")
        self.assertEqual(amount(Decimal("4512.3")), "4,512.3")
        self.assertEqual(amount(Decimal("0")), "0")
        self.assertEqual(amount(Decimal("0.0000001234")), "1.23e-7")
        self.assertEqual(amount(None), "—")

    def test_pnl_class(self):
        self.assertEqual(pnl_class(Decimal("1")), "gain")
        self.assertEqual(pnl_class(Decimal("-0.5")), "loss")
        self.assertEqual(pnl_class(Decimal("0")), "neutral")
        self.assertEqual(pnl_class(None), "neutral")

    def test_short_address(self):
        address = "0xd8da6bf26964af9d7eed9e03e53415d37aa96045"
        self.assertEqual(short_address(address), "0xd8da…6045")
        self.assertEqual(short_address(address, 4), "0xd8…6045")
        self.assertEqual(short_address("0x1234"), "0x1234")
