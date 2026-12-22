from django.urls import path

from . import views

app_name = "reports"

urlpatterns = [
    path("", views.reports_view, name="reports"),
    path("revenue/", views.revenue_view, name="revenue"),
    path("ar-aging/", views.ar_aging_view, name="ar_aging"),
    path("ar-aging.csv", views.export_ar_aging_csv, name="export_ar_aging"),
    path("revenue.csv", views.export_revenue_csv, name="export_revenue"),
    path("subscriptions.csv", views.export_subscriptions_csv, name="export_subscriptions"),
    path("invoices.csv", views.export_invoices_csv, name="export_invoices"),
]
