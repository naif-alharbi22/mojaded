from datetime import date
from decimal import Decimal

import pytest
from django.urls import reverse

from activity.models import ActivityLog
from billing.models import Invoice
from billing.services import (
    CreditNoteError, SellerDetailsError, apply_vat, create_credit_note, create_invoice,
)
from billing.sharing import make_token, resolve_token
from organizations.models import Organization
from tests.conftest import make_org

D = Decimal
pytestmark = pytest.mark.django_db
VALID_VAT = "300000000000003"


@pytest.fixture
def seller(org_a):
    org_a.seller_name, org_a.vat_number = "Acme", VALID_VAT
    org_a.save()
    return org_a


def test_vat_calc_and_rounding(org_a):
    inv = Invoice(organization=org_a, due_date=date(2026, 3, 1))
    apply_vat(inv, D("10.03"))
    assert (inv.tax_amount, inv.amount) == (D("1.50"), D("11.53"))  # 1.5045 -> 1.50
    inv2 = Invoice(organization=org_a, due_date=date(2026, 3, 1))
    apply_vat(inv2, D("0.10"))
    assert inv2.tax_amount == D("0.02")  # 0.015 half-up


def test_org_vat_rate_configurable(org_a):
    org_a.vat_rate = D("5")
    inv = Invoice(organization=org_a, due_date=date(2026, 3, 1))
    apply_vat(inv, D("100"))
    assert inv.tax_amount == D("5.00")


@pytest.mark.parametrize("treatment", ["zero_rated", "exempt"])
def test_vat_exempt_zero_tax(org_a, treatment):
    inv = Invoice(organization=org_a, due_date=date(2026, 3, 1), vat_treatment=treatment)
    apply_vat(inv, D("100"))
    assert inv.tax_amount == 0 and inv.amount == D("100.00")


@pytest.mark.parametrize("bad", ["123", "400000000000004", "30000000000000a", "3000000000000033"])
def test_vat_number_validation(org_a, bad):
    from django.core.exceptions import ValidationError
    org_a.vat_number = bad
    with pytest.raises(ValidationError):
        org_a.full_clean(exclude=["slug", "owner"])


def test_issue_blocked_without_seller_details(org_a, data_a):
    Organization.objects.filter(pk=org_a.pk).update(vat_number="")
    org_a.refresh_from_db()
    sub = data_a[2]
    with pytest.raises(SellerDetailsError):
        create_invoice(sub)


def test_new_invoice_view_blocked_and_logged(owner_client, org_a, data_a):
    Organization.objects.filter(pk=org_a.pk).update(seller_name="")
    sub = data_a[2]
    before = Invoice.objects.count()
    owner_client.post(reverse("billing:new_invoices"), {
        "subscription": sub.id, "invoice_type": "manual", "subtotal": "10.00",
        "issue_date": "2026-01-01", "due_date": "2026-01-02"})
    assert Invoice.objects.count() == before
    assert ActivityLog.objects.filter(org_id=org_a.id, action="failed").exists()


def test_new_invoice_view_zero_rated_needs_reason(owner_client, seller, data_a):
    sub = data_a[2]
    data = {"subscription": sub.id, "invoice_type": "manual", "subtotal": "10.00",
            "vat_treatment": "exempt", "issue_date": "2026-01-01", "due_date": "2026-01-02"}
    before = Invoice.objects.count()
    owner_client.post(reverse("billing:new_invoices"), data)
    assert Invoice.objects.count() == before
    owner_client.post(reverse("billing:new_invoices"), {**data, "vat_exemption_reason": "Export"})
    inv = Invoice.objects.order_by("-id").first()
    assert inv.tax_amount == 0 and inv.vat_exemption_reason == "Export"


def test_over_credit_rejected_cumulative(seller, data_a):
    inv = Invoice(organization=seller, due_date=date(2026, 3, 1))
    apply_vat(inv, D("100"))
    inv.save()
    create_credit_note(inv, reason="r", amount=D("60"))
    with pytest.raises(CreditNoteError):
        create_credit_note(inv, reason="r", amount=D("60"))
    with pytest.raises(CreditNoteError):
        create_credit_note(inv, reason="", amount=D("1"))


def test_detail_page_shows_seller_buyer_qr(owner_client, seller, data_a):
    seller.commercial_registration = "1010123456"
    seller.save()
    inv = data_a[3]
    r = owner_client.get(reverse("billing:invoice_detail", args=[inv.id]))
    assert r.status_code == 200
    html = r.content.decode()
    assert VALID_VAT in html and "1010123456" in html and "<svg" in html
    assert reverse("billing:credit_note", args=[inv.id]) in html


def test_detail_cross_tenant_denied(owner_client, org_a, data_b):
    inv = data_b[3]
    assert owner_client.get(reverse("billing:invoice_detail", args=[inv.id])).status_code in (403, 404)
    r = owner_client.post(reverse("billing:share_link", args=[inv.id]))
    assert r["Content-Type"] != "application/json" and b"/billing/share/" not in r.content
    r = owner_client.get(reverse("billing:credit_note", args=[inv.id]))
    assert b"credit-note" not in r.content.lower() or r.status_code in (403, 404)
    assert not inv.credit_notes.exists()


def test_share_link_signed_scoped_logged(owner_client, seller, data_a):
    inv = data_a[3]
    r = owner_client.post(reverse("billing:share_link", args=[inv.id]))
    url = r.json()["url"]
    token = url.rstrip("/").split("/")[-1]
    assert resolve_token(token)[1].pk == inv.pk
    assert resolve_token(token + "x") is None
    assert ActivityLog.objects.filter(org_id=seller.id, action="sent", metadata__channel="link").exists()
    anon = owner_client.__class__()
    assert anon.get(url).status_code == 200


def test_share_link_expiry(seller, data_a, settings):
    token = make_token("inv", data_a[3])
    settings.INVOICE_LINK_MAX_AGE_DAYS = -1
    assert resolve_token(token) is None


def test_no_invoice_delete_route():
    from billing import urls
    assert not any("delete" in str(p.pattern) for p in urls.urlpatterns)


def test_settings_saves_company_info(owner_client, org_a):
    owner_client.post(reverse("setting:view_settings"), {
        "name": "X", "seller_name": "Acme", "seller_name_ar": "أكمي", "vat_number": VALID_VAT,
        "vat_rate": "15.00", "timezone": "Asia/Riyadh", "commercial_registration": "123",
        "address": "Riyadh", "phone": "+966500000000", "email": "a@b.co"})
    org_a.refresh_from_db()
    assert org_a.commercial_registration == "123" and org_a.seller_name_ar == "أكمي"


def test_list_has_actions_and_vat(owner_client, seller, data_a):
    html = owner_client.get(reverse("billing:billing")).content.decode()
    assert reverse("billing:invoice_detail", args=[data_a[3].id]) in html
    assert reverse("billing:credit_note", args=[data_a[3].id]) in html
