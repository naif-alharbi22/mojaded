from django.urls import path

from . import views

app_name = "reports"

urlpatterns = [
    path("", views.reports_view, name="reports"),
    path("revenue/", views.revenue_view, name="revenue"),
    path("ar-aging/", views.ar_aging_view, name="ar_aging"),
    path("ar-aging.csv", views.export_ar_aging_csv, name="export_ar_aging"),
    path("statement/<int:customer_id>/", views.customer_statement_view, name="statement"),
    path("statement/<int:customer_id>.csv", views.export_customer_statement_csv,
         name="export_statement"),
    path("saas-metrics/", views.saas_metrics_view, name="saas_metrics"),
    path("saas-metrics.csv", views.export_saas_metrics_csv, name="export_saas_metrics"),
    path("renewals/", views.renewals_view, name="renewals"),
    path("renewals.csv", views.export_renewals_csv, name="export_renewals"),
    path("revenue-recognition/", views.revenue_recognition_view, name="revenue_recognition"),
    path("revenue-recognition.csv", views.export_revenue_recognition_csv,
         name="export_revenue_recognition"),
    path("audit/", views.audit_view, name="audit"),
    path("audit.csv", views.export_audit_csv, name="export_audit"),
    path("documents/", views.doc_export_view, name="doc_export"),
    path("documents.csv", views.export_documents_csv, name="export_documents"),
    path("vat/", views.vat_summary_view, name="vat_summary"),
    path("vat/print/", views.vat_summary_print_view, name="vat_summary_print"),
    path("vat.csv", views.export_vat_summary_csv, name="export_vat_summary"),
    path("revenue.csv", views.export_revenue_csv, name="export_revenue"),
    path("subscriptions.csv", views.export_subscriptions_csv, name="export_subscriptions"),
    path("invoices.csv", views.export_invoices_csv, name="export_invoices"),
]
