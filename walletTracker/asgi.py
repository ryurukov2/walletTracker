"""ASGI entry point for the walletTracker project."""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "walletTracker.settings")
application = get_asgi_application()
