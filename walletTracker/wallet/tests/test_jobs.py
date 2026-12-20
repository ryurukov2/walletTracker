from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from ..models import Wallet
from ..services import jobs

ADDRESS = "0xd8da6bf26964af9d7eed9e03e53415d37aa96045"


@override_settings(WALLET_REFRESH_INTERVAL_SECONDS=600)
class NeedsRefreshTests(TestCase):
    def test_not_ready_or_never_refreshed(self):
        self.assertTrue(jobs.needs_refresh(Wallet(address=ADDRESS)))
        ready = Wallet(address=ADDRESS, status=Wallet.Status.READY)
        self.assertTrue(jobs.needs_refresh(ready))

    def test_fresh_and_stale(self):
        now = timezone.now()
        fresh = Wallet(address=ADDRESS, status=Wallet.Status.READY, last_refreshed=now - timedelta(seconds=60))
        stale = Wallet(address=ADDRESS, status=Wallet.Status.READY, last_refreshed=now - timedelta(seconds=601))
        self.assertFalse(jobs.needs_refresh(fresh))
        self.assertTrue(jobs.needs_refresh(stale))


class StartRefreshTests(TestCase):
    def tearDown(self):
        jobs._running.discard(ADDRESS)

    @mock.patch("walletTracker.wallet.services.jobs.threading.Thread")
    def test_one_refresh_per_address(self, thread):
        wallet = Wallet.objects.create(address=ADDRESS)
        self.assertTrue(jobs.start_refresh(wallet))
        self.assertTrue(jobs.is_refreshing(ADDRESS))
        self.assertFalse(jobs.start_refresh(wallet, force=True))
        thread.assert_called_once()
        self.assertEqual(thread.call_args.kwargs["args"], (wallet.pk, ADDRESS, False))
