from django.urls import path

from . import views

app_name = "reports"

urlpatterns = [
    path("", views.reports_view, name="reports"),
    path("subscriptions.csv", views.export_subscriptions_csv, name="export_subscriptions"),
    path("invoices.csv", views.export_invoices_csv, name="export_invoices"),
]
