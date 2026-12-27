from django.urls import path

from . import views

app_name = "api"

urlpatterns = [
    path("customers/", views.customers, name="customers"),
    path("subscriptions/", views.subscriptions, name="subscriptions"),
    path("invoices/", views.invoices, name="invoices"),
    path("credit-notes/", views.credit_notes, name="credit_notes"),
    path("metered-items/", views.metered_items, name="metered_items"),
    path("usage/", views.usage, name="usage"),
    path("payments/", views.payments, name="payments"),
]
