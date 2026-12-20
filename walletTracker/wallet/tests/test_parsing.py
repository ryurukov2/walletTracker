from decimal import Decimal

from django.test import SimpleTestCase

from ..services.parsing import ETH, parse_history, to_units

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


def internal(tx_hash, frm, to, value, ts=1000, is_error="0"):
    return {"hash": tx_hash, "blockNumber": "1", "timeStamp": str(ts), "from": frm, "to": to,
            "value": value, "isError": is_error}


class ParseHistoryEdgeTests(SimpleTestCase):
    def test_zero_value_call_only_costs_gas(self):
        history = parse_history(ME, [normal("0xz", ME, ROUTER, value="0")], [], [])
        (tx,) = history.transactions
        self.assertEqual(tx.kind, "other")
        self.assertEqual(history.balances, {ETH: -Decimal("0.000021")})

    def test_zero_value_token_transfer_is_ignored(self):
        history = parse_history(ME, [], [], [token_tx("0xs", OTHER, ME, "0")])
        (tx,) = history.transactions
        self.assertEqual(tx.kind, "other")
        self.assertNotIn(TOKEN, history.tokens)
        self.assertEqual(history.balances, {})

    def test_failed_tx_ignores_its_internal_transfers(self):
        history = parse_history(
            ME,
            [normal("0xf", ME, ROUTER, value=str(10**18), is_error="1")],
            [internal("0xf", ROUTER, ME, str(10**18))],
            [],
        )
        (tx,) = history.transactions
        self.assertEqual((tx.sent, tx.received), ({}, {}))
        self.assertEqual(history.balances[ETH], -Decimal("0.000021"))

    def test_failed_internal_transfer_is_skipped(self):
        history = parse_history(ME, [], [internal("0xi", ROUTER, ME, str(10**18), is_error="1")], [])
        self.assertEqual(history.transactions[0].received, {})
        self.assertEqual(history.balances, {})

    def test_failed_tx_from_someone_else_costs_nothing(self):
        history = parse_history(ME, [normal("0xf", OTHER, ME, value=str(10**18), is_error="1")], [], [])
        self.assertEqual(history.balances, {})

    def test_self_transfer_nets_to_zero_but_pays_gas(self):
        history = parse_history(
            ME, [normal("0xs", ME, ME, value=str(10**18))], [], [token_tx("0xs", ME, ME, "1000000")]
        )
        (tx,) = history.transactions
        self.assertEqual(tx.kind, "other")
        self.assertEqual(history.balances[ETH], -Decimal("0.000021"))
        self.assertEqual(history.balances[TOKEN], 0)

    def test_token_sale_paid_out_in_internal_eth(self):
        history = parse_history(
            ME,
            [normal("0xs", ME, ROUTER, value="0")],
            [internal("0xs", ROUTER, ME, str(5 * 10**17))],
            [token_tx("0xs", ME, ROUTER, "2000000")],
        )
        (tx,) = history.transactions
        self.assertEqual(tx.kind, "trade")
        self.assertEqual(tx.sent, {TOKEN: Decimal(2)})
        self.assertEqual(tx.received, {ETH: Decimal("0.5")})
        self.assertEqual(tx.fee_eth, Decimal("0.000021"))
        self.assertEqual(history.balances[ETH], Decimal("0.5") - Decimal("0.000021"))

    def test_gas_charged_on_token_only_transfer(self):
        history = parse_history(
            ME, [normal("0xt", ME, TOKEN, value="0")], [], [token_tx("0xt", ME, OTHER, "3000000")]
        )
        (tx,) = history.transactions
        self.assertEqual(tx.kind, "send")
        self.assertEqual(tx.fee_eth, Decimal("0.000021"))
        self.assertEqual(history.balances, {ETH: -Decimal("0.000021"), TOKEN: Decimal(-3)})

    def test_incoming_token_without_normal_tx_has_no_fee(self):
        history = parse_history(ME, [], [], [token_tx("0xa", OTHER, ME, "1000000")])
        self.assertEqual(history.transactions[0].fee_eth, 0)
        self.assertNotIn(ETH, history.balances)

    def test_token_decimals(self):
        zero = "0x5555555555555555555555555555555555555555"
        eighteen = "0x6666666666666666666666666666666666666666"
        odd = "0x7777777777777777777777777777777777777777"
        history = parse_history(ME, [], [], [
            token_tx("0x1", OTHER, ME, "7", contract=zero, decimals="0"),
            token_tx("0x2", OTHER, ME, str(15 * 10**17), contract=eighteen, decimals="18"),
            token_tx("0x3", OTHER, ME, "123456789", contract=odd, decimals="5"),
            token_tx("0x4", OTHER, ME, "9", contract=TOKEN, decimals=""),
        ])
        self.assertEqual(history.balances[zero], Decimal(7))
        self.assertEqual(history.balances[eighteen], Decimal("1.5"))
        self.assertEqual(history.balances[odd], Decimal("1234.56789"))
        self.assertEqual(history.balances[TOKEN], Decimal(9), "missing decimals default to 0")

    def test_multiple_transfers_of_same_token_in_one_tx_are_summed(self):
        history = parse_history(ME, [], [], [
            token_tx("0xm", OTHER, ME, "1000000"), token_tx("0xm", ROUTER, ME, "2000000"),
        ])
        (tx,) = history.transactions
        self.assertEqual(tx.received, {TOKEN: Decimal(3)})

    def test_rows_from_all_lists_merge_into_one_transaction(self):
        history = parse_history(
            ME,
            [normal("0xd", ME, ROUTER, value=str(10**18))],
            [internal("0xd", ROUTER, ME, str(10**17))],
            [token_tx("0xd", ROUTER, ME, "1000000")],
        )
        self.assertEqual(len(history.transactions), 1)
        self.assertEqual(history.transactions[0].sent, {ETH: Decimal("0.9")})

    def test_spam_token_metadata_is_truncated_and_defaulted(self):
        spam = token_tx("0xspam", OTHER, ME, "1")
        spam.update(tokenName="Visit " + "x" * 400, tokenSymbol="", contractAddress=TOKEN.upper().replace("0X", "0x"))
        history = parse_history(ME, [], [], [spam])
        info = history.tokens[TOKEN]
        self.assertEqual(len(info.name), 255)
        self.assertEqual(info.symbol, "???")

    def test_transactions_sorted_by_time_then_block(self):
        a = normal("0xa", OTHER, ME, value="1", ts=5)
        b = normal("0xb", OTHER, ME, value="1", ts=5)
        a["blockNumber"], b["blockNumber"] = "9", "8"
        c = normal("0xc", OTHER, ME, value="1", ts=1)
        history = parse_history(ME, [a, b, c], [], [])
        self.assertEqual([t.hash for t in history.transactions], ["0xc", "0xb", "0xa"])


class ToUnitsTests(SimpleTestCase):
    def test_exact_scaling(self):
        self.assertEqual(to_units("1500000000000000000", 18), Decimal("1.5"))
        self.assertEqual(to_units(1234567, 6), Decimal("1.234567"))
        self.assertEqual(to_units("42", 0), Decimal("42"))

    def test_large_values_keep_28_digits(self):
        # Decimal's default context keeps 28 significant digits, like the rest of the P/L maths
        raw = "1234567890123456789012345678"
        self.assertEqual(to_units(raw, 18), Decimal("1234567890.123456789012345678"))

    def test_empty_is_zero(self):
        self.assertEqual(to_units("", 18), Decimal(0))
        self.assertEqual(to_units(None, 18), Decimal(0))
