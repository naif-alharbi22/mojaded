from django.urls import path
from . import views

app_name = "billing"

urlpatterns = [
    path("", views.billing_view, name="billing"),
    path("new/", views.new_invoice, name="new_invoices"),
    path("mark-paid/<int:invoice_id>/", views.mark_paid_view, name="mark_paid"),
    path("credit/<int:invoice_id>/", views.credit_note_view, name="credit_note"),
    path("credit-note/<int:note_id>/print/", views.credit_note_print, name="credit_note_print"),
    path("<int:invoice_id>/print/", views.invoice_print, name="invoice_print"),
]
