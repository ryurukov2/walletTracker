from django.urls import path

from . import views

urlpatterns = [
    path("", views.index, name="index"),
    path("search/", views.search, name="search"),
    path("wallet/<str:address>/", views.wallet_detail, name="wallet-detail"),
    path("wallet/<str:address>/status/", views.wallet_status, name="wallet-status"),
    path("wallet/<str:address>/refresh/", views.wallet_refresh, name="wallet-refresh"),
    path("wallet/<str:address>/holdings.csv", views.wallet_csv, name="wallet-csv"),
    path("wallet/<str:address>/transactions/", views.TransactionListView.as_view(), name="wallet-transactions"),
]
