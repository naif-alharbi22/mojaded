from django.urls import path
from . import views

app_name = "billing"

urlpatterns = [
    path("", views.billing_view, name="billing"),
    path("new/", views.new_invoice, name="new_invoices"),
    path("mark-paid/<int:invoice_id>/", views.mark_paid_view, name="mark_paid"),
    path("payments/<int:invoice_id>/", views.payments_view, name="payments"),
    path("payments/<int:invoice_id>/retry/", views.retry_payment_view, name="retry_payment"),
    path("payments/reverse/<int:payment_id>/", views.reverse_payment_view, name="reverse_payment"),
    path("credit/<int:invoice_id>/", views.credit_note_view, name="credit_note"),
    path("credit-note/<int:note_id>/refund/", views.refund_view, name="refund"),
    path("refund/<int:refund_id>/retry/", views.retry_refund_view, name="retry_refund"),
    path("credit-note/<int:note_id>/print/", views.credit_note_print, name="credit_note_print"),
    path("<int:invoice_id>/send/", views.send_invoice_view, name="send_invoice"),
    path("credit-note/<int:note_id>/send/", views.send_credit_note_view, name="send_credit_note"),
    path("zatca/<int:submission_id>/retry/", views.zatca_retry_view, name="zatca_retry"),
    path("<int:invoice_id>/xml/", views.invoice_xml, name="invoice_xml"),
    path("credit-note/<int:note_id>/xml/", views.credit_note_xml, name="credit_note_xml"),
    path("share/<str:token>/", views.shared_document, name="shared_document"),
    path("share/<str:token>/pay/", views.shared_pay, name="shared_pay"),
    path("portal/<str:token>/", views.portal_home, name="portal_home"),
    path("portal/<str:token>/subscription/<int:subscription_id>/change-plan/", views.portal_change_plan, name="portal_change_plan"),
    path("portal/<str:token>/subscription/<int:subscription_id>/pause/", views.portal_pause, name="portal_pause"),
    path("portal/<str:token>/subscription/<int:subscription_id>/resume/", views.portal_resume, name="portal_resume"),
    path("portal/<str:token>/payment-method/", views.portal_method_add, name="portal_method_add"),
    path("portal/<str:token>/payment-method/<int:method_id>/remove/", views.portal_method_remove, name="portal_method_remove"),
    path("portal/<str:token>/invoice/<int:invoice_id>/", views.portal_invoice, name="portal_invoice"),
    path("portal/<str:token>/invoice/<int:invoice_id>/pay/", views.portal_pay, name="portal_pay"),
    path("portal/<str:token>/credit-note/<int:note_id>/", views.portal_credit_note, name="portal_credit_note"),
    path("customer/<int:customer_id>/portal/send/", views.portal_send, name="portal_send"),
    path("customer/<int:customer_id>/portal/revoke/", views.portal_revoke, name="portal_revoke"),
    path("webhooks/<str:provider>/", views.payment_webhook, name="payment_webhook"),
    path("<int:invoice_id>/", views.invoice_detail, name="invoice_detail"),
    path("<int:invoice_id>/share-link/", views.share_link_view, name="share_link"),
    path("<int:invoice_id>/print/", views.invoice_print, name="invoice_print"),
]
