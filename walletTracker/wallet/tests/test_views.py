import csv
import io
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from ..models import Holding, Token, Transaction, Wallet
from ..templatetags.wallet_format import amount, price, usd

ADDRESS = "0xd8da6bf26964af9d7eed9e03e53415d37aa96045"


@mock.patch("walletTracker.wallet.views.jobs.start_refresh")
class WalletViewTests(TestCase):
    def test_search_redirects_to_normalized_address(self, start_refresh):
        resp = self.client.post(reverse("search"), {"address": "  " + ADDRESS.upper().replace("0X", "0x")})
        self.assertRedirects(resp, reverse("wallet-detail", args=[ADDRESS]), fetch_redirect_response=False)

    def test_search_rejects_invalid_address(self, start_refresh):
        resp = self.client.post(reverse("search"), {"address": "not-an-address"}, follow=True)
        self.assertContains(resp, "doesn&#x27;t look like an Ethereum address")
        self.assertFalse(Wallet.objects.exists())

    def test_new_wallet_starts_background_job(self, start_refresh):
        resp = self.client.get(reverse("wallet-detail", args=[ADDRESS]))
        self.assertContains(resp, "Crunching the numbers")
        start_refresh.assert_called_once()

    def test_ready_wallet_renders_holdings_without_refresh(self, start_refresh):
        wallet = Wallet.objects.create(
            address=ADDRESS, status=Wallet.Status.READY, last_refreshed=timezone.now(),
            balance_usd=Decimal("1234.5"), realized_pnl_usd=Decimal(100),
        )
        token = Token.objects.create(contract="eth", name="Ethereum", symbol="ETH", decimals=18, price_usd=3000)
        Holding.objects.create(wallet=wallet, token=token, balance=Decimal("0.4115"), value_usd=Decimal("1234.5"))
        Transaction.objects.create(wallet=wallet, hash="0xabc", block=1, timestamp=timezone.now(),
                                   kind="receive", received_token=token, received_amount=1)

        spam = Token.objects.create(contract="0x" + "9" * 40, name="Visit scam.io", symbol="SCAM",
                                    decimals=0, is_suspicious=True)
        Transaction.objects.create(wallet=wallet, hash="0xspam", block=2, timestamp=timezone.now(),
                                   kind="receive", received_token=spam, received_amount=1)

        resp = self.client.get(reverse("wallet-detail", args=[ADDRESS]))
        self.assertContains(resp, "$1,234.50")
        self.assertNotContains(resp, "SCAM")
        self.assertContains(resp, "ETH")
        start_refresh.assert_not_called()

        resp = self.client.get(reverse("wallet-transactions", args=[ADDRESS]) + "?kind=receive")
        self.assertContains(resp, "0xabc")

        resp = self.client.get(reverse("wallet-transactions", args=[ADDRESS]) + "?token=eth&kind=receive")
        self.assertContains(resp, "ETH transactions")
        self.assertContains(resp, "0xabc")
        self.assertEqual(resp.context["paginator"].count, 1)
        resp = self.client.get(reverse("wallet-transactions", args=[ADDRESS]) + "?token=" + spam.contract)
        self.assertEqual(resp.context["paginator"].count, 0)

    def test_status_endpoint(self, start_refresh):
        Wallet.objects.create(address=ADDRESS, status=Wallet.Status.ERROR, error_message="boom")
        data = self.client.get(reverse("wallet-status", args=[ADDRESS])).json()
        self.assertEqual((data["status"], data["error"]), ("error", "boom"))

    def test_retry_resets_error_state(self, start_refresh):
        Wallet.objects.create(address=ADDRESS, status=Wallet.Status.ERROR, error_message="boom")
        self.client.post(reverse("wallet-refresh", args=[ADDRESS]))
        self.assertEqual(Wallet.objects.get().status, Wallet.Status.PENDING)
        start_refresh.assert_called_once_with(mock.ANY, force=True)


@mock.patch("walletTracker.wallet.views.jobs.start_refresh")
class WalletStateTests(TestCase):
    def test_invalid_address_shows_message_not_404(self, start_refresh):
        resp = self.client.get(reverse("wallet-detail", args=["0x123<script>"]))
        self.assertEqual(resp.status_code, 400)
        self.assertContains(resp, "look like an Ethereum address", status_code=400)
        self.assertNotContains(resp, "<script>", status_code=400)
        self.assertFalse(Wallet.objects.exists())
        start_refresh.assert_not_called()

    def test_wallet_without_transactions(self, start_refresh):
        Wallet.objects.create(address=ADDRESS, status=Wallet.Status.READY, last_refreshed=timezone.now())
        resp = self.client.get(reverse("wallet-detail", args=[ADDRESS]))
        self.assertContains(resp, "No transactions found")
        self.assertNotContains(resp, "Download CSV")

    def test_rate_limit_error_is_friendly(self, start_refresh):
        Wallet.objects.create(address=ADDRESS, status=Wallet.Status.ERROR,
                              error_message="Etherscan txlist: rate limited")
        resp = self.client.get(reverse("wallet-detail", args=[ADDRESS]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "rate limiting us right now")
        self.assertContains(resp, "Try again")
        start_refresh.assert_not_called()

    def test_rate_limit_match_needs_http_429(self, start_refresh):
        from ..views import friendly_error
        self.assertIn("rate limiting", friendly_error("api.geckoterminal.com: HTTP 429"))
        self.assertIn("rate limiting", friendly_error("Etherscan tokentx: Max rate limit reached"))
        odd = "Etherscan txlist: block 14290 not found"
        self.assertEqual(friendly_error(odd), odd)

    def test_friendly_error_other_cases(self, start_refresh):
        from ..views import friendly_error
        self.assertIn("not available", friendly_error("Etherscan: Missing/Invalid API Key"))
        self.assertIn("not available", friendly_error("NOTOK api_key not set"))
        self.assertIn("could not be reached", friendly_error("GeckoTerminal: HTTP 502"))
        self.assertIn("could not be reached", friendly_error("Binance: empty response"))
        self.assertEqual(friendly_error(""), "An unexpected error occurred.")
        self.assertEqual(friendly_error(None), "An unexpected error occurred.")

    def test_provider_failure_is_friendly(self, start_refresh):
        Wallet.objects.create(address=ADDRESS, status=Wallet.Status.ERROR,
                              error_message="api.etherscan.io request failed: timeout")
        resp = self.client.get(reverse("wallet-detail", args=[ADDRESS]))
        self.assertContains(resp, "could not be reached")

    def test_pending_wallet_shows_loading(self, start_refresh):
        Wallet.objects.create(address=ADDRESS)
        resp = self.client.get(reverse("wallet-detail", args=[ADDRESS]))
        self.assertContains(resp, "spinner--large")


@mock.patch("walletTracker.wallet.views.jobs.start_refresh")
class WalletCsvTests(TestCase):
    def test_csv_export_escapes_formulas(self, start_refresh):
        wallet = Wallet.objects.create(address=ADDRESS, status=Wallet.Status.READY, last_refreshed=timezone.now())
        evil = Token.objects.create(contract="0x" + "1" * 40, name='=HYPERLINK("http://x","a,b")',
                                    symbol="@SUM", decimals=18, price_usd=Decimal("2"))
        Holding.objects.create(wallet=wallet, token=evil, balance=Decimal("3"), value_usd=Decimal("6"),
                               bought_amount=3, avg_buy_price_usd=Decimal("1"),
                               realized_pnl_usd=Decimal("-1"), unrealized_pnl_usd=Decimal("3"))

        resp = self.client.get(reverse("wallet-csv", args=[ADDRESS]))
        self.assertEqual(resp["Content-Type"], "text/csv; charset=utf-8")
        day = timezone.localdate(wallet.last_refreshed).isoformat()
        self.assertEqual(resp["Content-Disposition"], f'attachment; filename="wallet-{ADDRESS}-{day}.csv"')
        rows = list(csv.reader(io.StringIO(resp.content.decode())))
        self.assertEqual(rows[0][:3], ["token", "symbol", "balance"])
        self.assertEqual(rows[1][0], '\'=HYPERLINK("http://x","a,b")')
        self.assertEqual(rows[1][1], "'@SUM")
        self.assertEqual(rows[1][6], "-1.00")  # numbers are left alone

        page = self.client.get(reverse("wallet-detail", args=[ADDRESS]))
        self.assertContains(page, reverse("wallet-csv", args=[ADDRESS]))

    def test_csv_guard_handles_whitespace_and_fullwidth(self, start_refresh):
        from ..views import csv_safe
        for evil in ["  =1+1", "\n=cmd", "\uff1dSUM(A1)", "\uff0b1", "\uff0d1", "\uff20x", "\t=1"]:
            self.assertTrue(csv_safe(evil).startswith("'"), evil)
        self.assertEqual(csv_safe("Uniswap"), "Uniswap")
        self.assertEqual(csv_safe(" USDC"), " USDC")

    def test_csv_requires_ready_wallet_and_valid_address(self, start_refresh):
        Wallet.objects.create(address=ADDRESS)
        resp = self.client.get(reverse("wallet-csv", args=[ADDRESS]))
        self.assertRedirects(resp, reverse("wallet-detail", args=[ADDRESS]), fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse("wallet-csv", args=["0xnope"])).status_code, 404)


class FormattingTests(TestCase):
    def test_filters(self):
        self.assertEqual(usd(Decimal("-1234.567")), "-$1,234.57")
        self.assertEqual(usd(Decimal("5"), True), "+$5.00")
        self.assertEqual(usd(None), "—")
        self.assertEqual(price(Decimal("0.25")), "$0.2500")
        self.assertEqual(amount(Decimal("7387158.168")), "7.39M")
        self.assertEqual(amount(Decimal("1.50000")), "1.5")
        self.assertEqual(amount(Decimal("0.000123456")), "0.0001235")
        self.assertEqual(price(Decimal("0.00001404")), "$0.00001404")
