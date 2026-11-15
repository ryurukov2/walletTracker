from decimal import Decimal

from django.test import SimpleTestCase

from ..services.parsing import ETH, parse_history

ME = "0x1111111111111111111111111111111111111111"
OTHER = "0x2222222222222222222222222222222222222222"
ROUTER = "0x3333333333333333333333333333333333333333"
TOKEN = "0x4444444444444444444444444444444444444444"


def normal(tx_hash, frm, to, value="0", ts=1000, is_error="0", gas_used="21000", gas_price="1000000000"):
    return {"hash": tx_hash, "blockNumber": "1", "timeStamp": str(ts), "from": frm, "to": to,
            "value": value, "isError": is_error, "gasUsed": gas_used, "gasPrice": gas_price}


def token_tx(tx_hash, frm, to, value, ts=1000, contract=TOKEN, decimals="6"):
    return {"hash": tx_hash, "blockNumber": "1", "timeStamp": str(ts), "from": frm, "to": to, "value": value,
            "contractAddress": contract, "tokenName": "Test", "tokenSymbol": "TST", "tokenDecimal": decimals}


class ParseHistoryTests(SimpleTestCase):
    def test_eth_receive_and_send_with_fee(self):
        history = parse_history(
            ME,
            [normal("0xa", OTHER, ME, value=str(10**18), ts=1), normal("0xb", ME, OTHER, value=str(4 * 10**17), ts=2)],
            [], [],
        )
        received, sent = history.transactions
        self.assertEqual(received.kind, "receive")
        self.assertEqual(received.fee_eth, 0, "fee is paid by the sender, not the recipient")
        self.assertEqual(sent.kind, "send")
        self.assertEqual(sent.fee_eth, Decimal("0.000021"))
        self.assertEqual(history.balances[ETH], Decimal("0.6") - Decimal("0.000021"))

    def test_swap_combines_normal_and_token_transfers(self):
        history = parse_history(
            ME,
            [normal("0xs", ME, ROUTER, value=str(10**18))],
            [],
            [token_tx("0xs", ROUTER, ME, "2500000000")],
        )
        (tx,) = history.transactions
        self.assertEqual(tx.kind, "trade")
        self.assertEqual(tx.sent, {ETH: Decimal(1)})
        self.assertEqual(tx.received, {TOKEN: Decimal(2500)})
        self.assertEqual(history.tokens[TOKEN].symbol, "TST")

    def test_failed_transaction_only_costs_gas(self):
        history = parse_history(
            ME, [normal("0xf", ME, ROUTER, value=str(10**18), is_error="1")], [], []
        )
        (tx,) = history.transactions
        self.assertTrue(tx.is_error)
        self.assertEqual(tx.sent, {})
        self.assertEqual(history.balances[ETH], -Decimal("0.000021"))

    def test_eth_refund_is_netted(self):
        history = parse_history(
            ME,
            [normal("0xr", ME, ROUTER, value=str(10**18))],
            [{"hash": "0xr", "blockNumber": "1", "timeStamp": "1000", "from": ROUTER, "to": ME,
              "value": str(2 * 10**17), "isError": "0"}],
            [token_tx("0xr", ROUTER, ME, "1000000")],
        )
        (tx,) = history.transactions
        self.assertEqual(tx.sent, {ETH: Decimal("0.8")})

    def test_addresses_are_case_insensitive(self):
        history = parse_history(ME.upper().replace("0X", "0x"), [], [], [token_tx("0xc", OTHER, ME, "5000000")])
        self.assertEqual(history.balances[TOKEN], Decimal(5))
