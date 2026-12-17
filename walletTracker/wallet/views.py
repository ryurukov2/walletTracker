import csv
import re

from django.contrib import messages
from django.http import Http404, HttpResponse, JsonResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import ListView

from django.db.models import Q

from .models import Token, Transaction, Wallet
from .services import jobs

ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
RATE_LIMIT_RE = re.compile(r"\b(http|status) 429\b")
EXAMPLE_WALLETS = [
    ("vitalik.eth", "0xd8da6bf26964af9d7eed9e03e53415d37aa96045"),
]


# Hide transactions that only move airdropped spam tokens (often phishing links in disguise).
NOT_SPAM = ~Q(sent_token__is_suspicious=True) & ~Q(received_token__is_suspicious=True)


def normalize_address(raw: str) -> str | None:
    raw = (raw or "").strip()
    return raw.lower() if ADDRESS_RE.match(raw) else None


def _wallet_or_404(address: str) -> Wallet:
    normalized = normalize_address(address)
    if not normalized:
        raise Http404("Invalid address")
    return get_object_or_404(Wallet, address=normalized)


def index(request):
    return render(request, "wallet/index.html", {"examples": EXAMPLE_WALLETS})


def search(request):
    raw = request.POST.get("address") or request.GET.get("address", "")
    address = normalize_address(raw)
    if not address:
        messages.error(request, "That doesn't look like an Ethereum address (0x followed by 40 hex characters).")
        return redirect("index")
    return redirect("wallet-detail", address=address)


def friendly_error(message: str) -> str:
    """Turn a raw provider error into something a visitor can act on."""
    text = (message or "").lower()
    if "rate limit" in text or RATE_LIMIT_RE.search(text):
        return "The data providers are rate limiting us right now. Please wait a minute and try again."
    if "api_key" in text or "api key" in text:
        return "The blockchain data service is not available at the moment. Please try again later."
    if "request failed" in text or "http 5" in text or "empty response" in text:
        return "A data provider could not be reached. Please try again in a moment."
    return message or "An unexpected error occurred."


def wallet_detail(request, address):
    normalized = normalize_address(address)
    if not normalized:
        context = {"examples": EXAMPLE_WALLETS, "invalid_address": address}
        return render(request, "wallet/index.html", context, status=400)
    if normalized != address:
        return redirect("wallet-detail", address=normalized)

    wallet, _ = Wallet.objects.get_or_create(address=normalized)
    if wallet.status != Wallet.Status.ERROR and jobs.needs_refresh(wallet):
        jobs.start_refresh(wallet)

    context = {
        "wallet": wallet,
        "is_refreshing": jobs.is_refreshing(wallet.address),
        "error_text": friendly_error(wallet.error_message),
    }
    if wallet.status == Wallet.Status.READY:
        context.update(
            holdings=wallet.holdings.select_related("token"),
            recent_transactions=wallet.transactions.filter(NOT_SPAM)
            .exclude(kind=Transaction.Kind.OTHER)
            .select_related("sent_token", "received_token", "trade")[:15],
            is_empty=not wallet.transactions.exists() and not wallet.holdings.exists(),
        )
    return render(request, "wallet/detail.html", context)


def wallet_status(request, address):
    wallet = _wallet_or_404(address)
    return JsonResponse(
        {
            "status": wallet.status,
            "refreshing": jobs.is_refreshing(wallet.address),
            "last_refreshed": wallet.last_refreshed.isoformat() if wallet.last_refreshed else None,
            "error": wallet.error_message,
        }
    )


@require_POST
def wallet_refresh(request, address):
    wallet = _wallet_or_404(address)
    if wallet.status == Wallet.Status.ERROR:
        wallet.status, wallet.error_message = Wallet.Status.PENDING, ""
        wallet.save(update_fields=["status", "error_message"])
    jobs.start_refresh(wallet, force=True)
    return redirect("wallet-detail", address=wallet.address)


FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\uff1d", "\uff0b", "\uff0d", "\uff20")
CSV_COLUMNS = ["token", "symbol", "balance", "avg_cost_usd", "current_price_usd", "value_usd",
               "realized_pnl_usd", "unrealized_pnl_usd"]


def csv_safe(value) -> str:
    """Neutralise spreadsheet formulas in untrusted text (token names come from the chain)."""
    text = "" if value is None else str(value)
    risky = text.startswith(FORMULA_PREFIXES) or text.lstrip().startswith(FORMULA_PREFIXES)
    return "'" + text if risky else text


def wallet_csv(request, address):
    wallet = _wallet_or_404(address)
    if wallet.status != Wallet.Status.READY:
        return redirect("wallet-detail", address=wallet.address)
    # date the file by its data snapshot, so repeat exports don't all share one name
    day = timezone.localdate(wallet.last_refreshed) if wallet.last_refreshed else timezone.localdate()
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="wallet-{wallet.address}-{day.isoformat()}.csv"'
    writer = csv.writer(response)
    writer.writerow(CSV_COLUMNS)
    for h in wallet.holdings.select_related("token"):
        writer.writerow([
            csv_safe(h.token.name),
            csv_safe(h.token.symbol),
            h.balance,
            "" if h.avg_buy_price_usd is None else h.avg_buy_price_usd,
            "" if h.token.price_usd is None else h.token.price_usd,
            h.value_usd,
            h.realized_pnl_usd,
            h.unrealized_pnl_usd,
        ])
    return response


class TransactionListView(ListView):
    template_name = "wallet/transactions.html"
    context_object_name = "transactions"
    paginate_by = 25

    def get_queryset(self):
        self.wallet = _wallet_or_404(self.kwargs["address"])
        qs = self.wallet.transactions.filter(NOT_SPAM).select_related("sent_token", "received_token", "trade")
        self.kind = self.request.GET.get("kind", "")
        if self.kind in Transaction.Kind.values:
            qs = qs.filter(kind=self.kind)
        else:
            self.kind = ""

        self.token = self.holding = None
        contract = self.request.GET.get("token", "").lower()
        if contract:
            self.token = get_object_or_404(Token, contract=contract)
            self.holding = self.wallet.holdings.filter(token=self.token).first()
            qs = qs.filter(Q(sent_token=self.token) | Q(received_token=self.token))
        return qs

    def get_context_data(self, **kwargs):
        # Query string for the other active filter, so tabs/pagination keep it.
        params = QueryDict(mutable=True)
        if self.token:
            params["token"] = self.token.contract
        token_query = params.urlencode()
        if self.kind:
            params["kind"] = self.kind
        return super().get_context_data(
            wallet=self.wallet,
            kind=self.kind,
            kinds=Transaction.Kind.choices,
            token=self.token,
            holding=self.holding,
            token_query=token_query,
            filter_query=params.urlencode(),
            **kwargs,
        )
