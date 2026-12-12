"""Minimal in-process background jobs for wallet refreshes.

Each wallet is refreshed in its own daemon thread, with at most one refresh per
address in flight. This keeps the project dependency-free; for a multi-process
deployment this would be swapped for a real task queue (Celery, RQ, ...).
"""

from __future__ import annotations

import logging
import threading
from datetime import timedelta

from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone

from ..models import Wallet
from .pipeline import refresh_wallet

logger = logging.getLogger(__name__)

_running: set[str] = set()
_lock = threading.Lock()


def is_refreshing(address: str) -> bool:
    with _lock:
        return address in _running


def needs_refresh(wallet: Wallet) -> bool:
    if wallet.status != Wallet.Status.READY or wallet.last_refreshed is None:
        return True
    max_age = timedelta(seconds=settings.WALLET_REFRESH_INTERVAL_SECONDS)
    return timezone.now() - wallet.last_refreshed > max_age


def start_refresh(wallet: Wallet, force: bool = False) -> bool:
    """Start a background refresh unless one is already running. Returns True if started."""
    with _lock:
        if wallet.address in _running:
            return False
        _running.add(wallet.address)
    threading.Thread(target=_worker, args=(wallet.pk, wallet.address, force), daemon=True).start()
    return True


def _worker(wallet_id: int, address: str, force: bool = False) -> None:
    close_old_connections()
    try:
        wallet = Wallet.objects.get(pk=wallet_id)
        refresh_wallet(wallet, force=force)
        logger.info("Refreshed wallet %s", address)
    except Exception as exc:
        logger.exception("Refreshing wallet %s failed", address)
        # Keep showing stale data if we have it; only surface the error otherwise.
        Wallet.objects.filter(pk=wallet_id).exclude(status=Wallet.Status.READY).update(
            status=Wallet.Status.ERROR, error_message=str(exc)[:500]
        )
    finally:
        with _lock:
            _running.discard(address)
        close_old_connections()
