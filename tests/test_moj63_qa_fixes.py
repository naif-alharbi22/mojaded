from datetime import date
from decimal import Decimal

import pytest
from django.urls import reverse

from activity.models import ActivityLog
from billing.models import Invoice
from billing.services import create_credit_note
from billing.sharing import make_token

pytestmark = pytest.mark.django_db
VALID_VAT = "300000000000003"
HX = {"HTTP_HX_REQUEST": "true"}


@pytest.fixture
def seller(org_a):
    org_a.seller_name, org_a.seller_name_ar = "Acme", "أكمي"
    org_a.vat_number, org_a.commercial_registration, org_a.address = VALID_VAT, "1010123456", "Riyadh St 1"
    org_a.save()
    return org_a


def test_dashboard_renders_with_seller_blocked_and_share_rows(owner_client, org_a, data_a):
    ActivityLog.objects.create(org_id=org_a.id, action="failed", entity_type="invoice", entity_id=0,
                               metadata={"attempted": "issue", "error": "x"})
    ActivityLog.objects.create(org_id=org_a.id, action="sent", entity_type="invoice", entity_id=1,
                               metadata={"document_number": "INV-1", "channel": "link"})
    assert owner_client.get(reverse("dashboard:dashboard")).status_code == 200


@pytest.mark.parametrize("bad", ["12345", "abc", "400000000000003", "300000000000004"])
def test_company_profile_shows_vat_errors(owner_client, org_a, bad):
    r = owner_client.post(reverse("setting:view_settings"), {
        "name": "X", "vat_number": bad, "vat_rate": "15.00", "timezone": "Asia/Riyadh"}, **HX)
    assert r.status_code == 200
    assert r["HX-Retarget"] == "#org-form" and r["HX-Reswap"] == "outerHTML"
    assert 'id="org-form"' in r.content.decode()
    assert "text-red-400" in r.content.decode()
    org_a.refresh_from_db()
    assert org_a.vat_number != bad


def test_invoice_modal_retry_swaps_whole_dialog(owner_client, seller, data_a):
    r = owner_client.get(reverse("billing:new_invoices"))
    assert 'hx-swap="outerHTML"' in r.content.decode()
    r = owner_client.get(reverse("billing:credit_note", args=[data_a[3].id]))
    assert 'hx-swap="outerHTML"' in r.content.decode()


def test_manual_invoice_inherits_customer_exempt(owner_client, seller, data_a):
    customer, sub = data_a[0], data_a[2]
    customer.vat_treatment, customer.vat_exemption_reason = "exempt", "Export"
    customer.save()
    owner_client.post(reverse("billing:new_invoices"), {
        "subscription": sub.id, "invoice_type": "manual", "subtotal": "100.00",
        "issue_date": "2026-01-01", "due_date": "2026-01-02"})
    inv = Invoice.objects.order_by("-id").first()
    assert inv.vat_treatment == "exempt" and inv.tax_amount == 0 and inv.vat_exemption_reason == "Export"


def test_over_credit_error_translated(owner_client, seller, data_a):
    inv = data_a[3]
    create_credit_note(inv, reason="r", amount=Decimal("5"))
    owner_client.cookies["django_language"] = "ar"
    r = owner_client.post(reverse("billing:credit_note", args=[inv.id]), {"reason": "r", "amount": "50"})
    html = r.content.decode()
    assert "Credit exceeds" not in html and "يتجاوز" in html


def test_seller_block_links_to_settings(owner_client, org_a, data_a):
    from organizations.models import Organization
    Organization.objects.filter(pk=org_a.pk).update(vat_number="")
    r = owner_client.post(reverse("billing:new_invoices"), {
        "subscription": data_a[2].id, "invoice_type": "manual", "subtotal": "10.00",
        "issue_date": "2026-01-01", "due_date": "2026-01-02"})
    assert reverse("setting:view_settings") in r.content.decode()


def test_detail_refreshes_on_refresh_event_and_formats(owner_client, seller, data_a):
    r = owner_client.get(reverse("billing:invoice_detail", args=[data_a[3].id]))
    html = r.content.decode()
    assert 'hx-trigger="refresh from:body"' in html and 'id="invoice-detail"' in html


def test_print_and_share_match_detail(owner_client, seller, data_a):
    customer, inv = data_a[0], data_a[3]
    customer.vat_number = "300000000000003"
    customer.save()
    inv = Invoice.objects.create(organization=seller, subscription=data_a[2], amount=Decimal("10.00"),
                                 subtotal=Decimal("10.00"), due_date=date(2026, 2, 1),
                                 vat_treatment="exempt", vat_exemption_reason="Export goods")
    url = reverse("billing:shared_document", args=[make_token("inv", inv)])
    for r in (owner_client.get(reverse("billing:invoice_print", args=[inv.id])), owner_client.get(url)):
        html = r.content.decode()
        for needle in ("1010123456", "Riyadh St 1", "أكمي", "Acme", "Export goods", "Exempt", "300000000000003", "plan-a"):
            assert needle in html, needle


def test_english_log_labels_and_numbers(owner_client, seller, data_a):
    inv = data_a[3]
    create_credit_note(inv, reason="r", amount=Decimal("2"), user=seller.owner_user)
    owner_client.cookies["django_language"] = "en"
    html = owner_client.get(reverse("billing:invoice_detail", args=[inv.id]), HTTP_ACCEPT_LANGUAGE="en").content.decode()
    assert "Credit note" in html and "إشعار دائن" not in html
    owner_client.cookies["django_language"] = "ar"
    html = owner_client.get(reverse("billing:billing")).content.decode()
    assert "10,00" not in html and "10.00" in html
