from django.db import models

# Token amounts can be very large (spam tokens mint 1e30+ units), so give
# them plenty of integer digits on top of 18 decimals of precision.
AMOUNT = dict(max_digits=100, decimal_places=18)
PRICE = dict(max_digits=40, decimal_places=12)
USD = dict(max_digits=40, decimal_places=2)


class Wallet(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Calculating"
        READY = "ready", "Ready"
        ERROR = "error", "Error"

    address = models.CharField(max_length=42, unique=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    error_message = models.TextField(blank=True)
    last_refreshed = models.DateTimeField(null=True, blank=True)
    truncated_history = models.BooleanField(
        default=False, help_text="Etherscan returned its maximum page size, so history may be incomplete."
    )

    # Aggregates over the wallet's holdings, computed on every refresh.
    balance_usd = models.DecimalField(**USD, default=0)
    spent_usd = models.DecimalField(**USD, default=0)
    received_usd = models.DecimalField(**USD, default=0)
    realized_pnl_usd = models.DecimalField(**USD, default=0)
    unrealized_pnl_usd = models.DecimalField(**USD, default=0)

    @property
    def total_pnl_usd(self):
        return self.realized_pnl_usd + self.unrealized_pnl_usd

    @property
    def total_pnl_percent(self):
        return (self.total_pnl_usd / self.spent_usd * 100) if self.spent_usd else None

    def __str__(self):
        return self.address


class Token(models.Model):
    contract = models.CharField(max_length=42, unique=True, help_text='"eth" for native ether')
    name = models.CharField(max_length=255)
    symbol = models.CharField(max_length=64)
    decimals = models.PositiveSmallIntegerField()
    image_url = models.URLField(max_length=500, blank=True)
    price_usd = models.DecimalField(**PRICE, null=True, blank=True)
    price_updated_at = models.DateTimeField(null=True, blank=True)
    is_suspicious = models.BooleanField(
        default=False, help_text="Not listed on any DEX (typically airdropped spam / phishing tokens)."
    )

    @property
    def is_native(self):
        return self.contract == "eth"

    def __str__(self):
        return self.symbol


class Transaction(models.Model):
    class Kind(models.TextChoices):
        TRADE = "trade", "Trade"
        SEND = "send", "Send"
        RECEIVE = "receive", "Receive"
        OTHER = "other", "Contract call"

    wallet = models.ForeignKey(Wallet, on_delete=models.CASCADE, related_name="transactions")
    hash = models.CharField(max_length=66)
    block = models.BigIntegerField()
    timestamp = models.DateTimeField()
    is_error = models.BooleanField(default=False)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    sent_token = models.ForeignKey(Token, on_delete=models.PROTECT, null=True, related_name="+")
    sent_amount = models.DecimalField(**AMOUNT, null=True)
    received_token = models.ForeignKey(Token, on_delete=models.PROTECT, null=True, related_name="+")
    received_amount = models.DecimalField(**AMOUNT, null=True)
    fee_eth = models.DecimalField(**AMOUNT, default=0)

    class Meta:
        ordering = ["-timestamp", "-block"]
        constraints = [models.UniqueConstraint(fields=["wallet", "hash"], name="unique_wallet_tx")]


class Trade(models.Model):
    """Pricing details for a transaction where one token was swapped for a quote asset."""

    transaction = models.OneToOneField(Transaction, on_delete=models.CASCADE, related_name="trade")
    token = models.ForeignKey(Token, on_delete=models.PROTECT, related_name="+")
    amount = models.DecimalField(**AMOUNT)
    is_buy = models.BooleanField()
    quote_symbol = models.CharField(max_length=16)
    price_usd = models.DecimalField(**PRICE)
    value_usd = models.DecimalField(**USD)


class Holding(models.Model):
    """A token position within a wallet, with cost-basis P/L from the wallet's trades."""

    wallet = models.ForeignKey(Wallet, on_delete=models.CASCADE, related_name="holdings")
    token = models.ForeignKey(Token, on_delete=models.PROTECT, related_name="+")
    balance = models.DecimalField(**AMOUNT)
    value_usd = models.DecimalField(**USD, default=0)
    bought_amount = models.DecimalField(**AMOUNT, default=0)
    sold_amount = models.DecimalField(**AMOUNT, default=0)
    spent_usd = models.DecimalField(**USD, default=0)
    received_usd = models.DecimalField(**USD, default=0)
    avg_buy_price_usd = models.DecimalField(**PRICE, null=True)
    realized_pnl_usd = models.DecimalField(**USD, default=0)
    unrealized_pnl_usd = models.DecimalField(**USD, default=0)

    class Meta:
        ordering = ["-value_usd"]
        constraints = [models.UniqueConstraint(fields=["wallet", "token"], name="unique_wallet_token")]

    @property
    def total_pnl_usd(self):
        return self.realized_pnl_usd + self.unrealized_pnl_usd

    @property
    def has_trades(self):
        return bool(self.bought_amount or self.sold_amount)
