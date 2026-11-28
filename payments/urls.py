from django.urls import path

from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("new/", views.request_new, name="request_new"),
    path("requests/", views.requests_list, name="requests"),
    path("r/<int:pk>/", views.request_detail, name="request_detail"),
    path("r/<int:pk>/voucher/", views.voucher, name="voucher"),
    path("r/<int:pk>/<str:action>/", views.request_action, name="request_action"),
    path("approvals/", views.approvals, name="approvals"),
    path("finance/", views.finance, name="finance"),
    path("finance/batch/", views.batch_create, name="batch_create"),
    path("finance/batch/<int:pk>/", views.batch_detail, name="batch_detail"),
    path("finance/batch/<int:pk>/bank.csv", views.batch_bank_csv, name="batch_bank_csv"),
    path("finance/quickbooks/", views.qb_export, name="qb_export"),
    path("finance/quickbooks/<int:pk>.csv", views.qb_download, name="qb_download"),
    path("budgets/", views.budgets, name="budgets"),
    path("inbox/", views.inbox, name="inbox"),
]
