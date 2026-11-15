from django.contrib import admin

from .models import Holding, Token, Trade, Transaction, Wallet


@admin.register(Wallet)
class WalletAdmin(admin.ModelAdmin):
    list_display = ("address", "status", "balance_usd", "realized_pnl_usd", "unrealized_pnl_usd", "last_refreshed")
    list_filter = ("status",)
    search_fields = ("address",)


@admin.register(Token)
class TokenAdmin(admin.ModelAdmin):
    list_display = ("symbol", "name", "contract", "price_usd", "is_suspicious")
    list_filter = ("is_suspicious",)
    search_fields = ("symbol", "name", "contract")


@admin.register(Transaction)
class TransactionAdmin(admin.ModelAdmin):
    list_display = ("hash", "wallet", "kind", "timestamp", "is_error")
    list_filter = ("kind", "is_error")
    search_fields = ("hash", "wallet__address")


admin.site.register(Trade)
admin.site.register(Holding)
