from django.urls import path
from . import views

app_name = "billing"

urlpatterns = [
    path("", views.billing_view, name="billing"),
    path("new/", views.new_invoice, name="new_invoices"),
    path("delete/<int:invoice_id>/", views.delete_invoice_view, name="delete_invoice"),
    path("mark-paid/<int:invoice_id>/", views.mark_paid_view, name="mark_paid"),
    path("edit/<int:invoice_id>/", views.edit_invoice, name="edit_invoice"),
    path("<int:invoice_id>/print/", views.invoice_print, name="invoice_print"),
]
