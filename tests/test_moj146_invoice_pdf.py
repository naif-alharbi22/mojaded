from datetime import date
from decimal import Decimal

import pytest
from django.urls import reverse

from activity.models import ActivityLog
from billing import pdf, portal
from billing.models import Invoice
from billing.services import apply_vat, create_credit_note

from .conftest import make_data

D = Decimal
pytestmark = pytest.mark.django_db


@pytest.fixture
def drawn(monkeypatch):
    """Capture every string the PDF renderer draws (text in PDFs is font-encoded)."""
    out = []
    real = pdf.text

    def spy(c, x, y, value, **kw):
        out.append(str(value))
        return real(c, x, y, value, **kw)
    monkeypatch.setattr(pdf, "text", spy)
    return out


def _vat_invoice(org, customer=None):
    org.seller_name = "شركة اختبار"
    org.seller_name_ar = "شركة اختبار المحدودة"
    org.vat_number = "300000000000003"
    org.save()
    _c, _p, sub, _i = make_data(org, "pdf")
    inv = Invoice(organization=org, subscription=sub, due_date=date(2026, 3, 1))
    apply_vat(inv, D("100.00"))
    inv.save()
    return inv


def test_invoice_pdf_matches_stored_totals_and_logs(owner_client, org_a, drawn):
    inv = _vat_invoice(org_a)
    before = (inv.amount, inv.tax_amount, inv.subtotal)
    r = owner_client.get(reverse("billing:invoice_pdf", args=[inv.id]))
    assert r.status_code == 200 and r["Content-Type"] == "application/pdf"
    assert r.content.startswith(b"%PDF") and inv.display_number in r["Content-Disposition"]
    joined = "|".join(drawn)
    assert f"{inv.amount:,.2f} SAR" in drawn and f"{inv.tax_amount:,.2f}" in drawn
    assert f"{inv.subtotal:,.2f}" in drawn and inv.display_number in joined
    assert "300000000000003" in joined
    inv.refresh_from_db()
    assert (inv.amount, inv.tax_amount, inv.subtotal) == before  # never altered
    assert ActivityLog.objects.filter(
        org_id=org_a.id, action="exported", entity_type="invoice", entity_id=inv.id).exists()


def test_arabic_is_shaped_and_font_embedded(owner_client, org_a):
    inv = _vat_invoice(org_a)
    shaped = pdf.shape("فاتورة")
    assert shaped != "فاتورة" and all(0xFB50 <= ord(ch) <= 0xFEFF for ch in shaped)  # presentation forms
    r = owner_client.get(reverse("billing:invoice_pdf", args=[inv.id]))
    assert b"NotoSansArabic" in r.content


def test_credit_note_pdf_references_original_invoice(owner_client, org_a, drawn):
    inv = _vat_invoice(org_a)
    note = create_credit_note(inv, reason="خطأ / mistake", amount=D("57.50"))
    r = owner_client.get(reverse("billing:credit_note_pdf", args=[note.id]))
    assert r.status_code == 200 and r.content.startswith(b"%PDF")
    assert any(inv.display_number in s for s in drawn) and note.display_number in drawn
    assert f"{note.amount:,.2f} SAR" in drawn and f"{note.tax_amount:,.2f}" in drawn
    assert ActivityLog.objects.filter(
        org_id=org_a.id, action="exported", entity_type="credit_note", entity_id=note.id).exists()


def test_cross_tenant_and_permission(client, owner_client, org_a, org_b):
    invb = _vat_invoice(org_b)
    noteb = create_credit_note(invb, reason="r")
    assert owner_client.get(reverse("billing:invoice_pdf", args=[invb.id])).status_code == 404
    assert owner_client.get(reverse("billing:credit_note_pdf", args=[noteb.id])).status_code == 404
    assert ActivityLog.objects.filter(action="exported").count() == 0


def test_anonymous_redirected(client, org_a):
    inv = _vat_invoice(org_a)
    r = client.get(reverse("billing:invoice_pdf", args=[inv.id]))
    assert r.status_code in (302, 401, 403)


def test_portal_signed_link_download_and_isolation(client, org_a, org_b):
    inv = _vat_invoice(org_a)
    note = create_credit_note(inv, reason="r")
    cust = inv.subscription.customer
    t = portal.issue_link(cust, None)
    r = client.get(reverse("billing:portal_invoice_pdf", args=[t, inv.pk]))
    assert r.status_code == 200 and r.content.startswith(b"%PDF")
    assert client.get(reverse("billing:portal_credit_note_pdf", args=[t, note.pk])).status_code == 200
    assert client.get(reverse("billing:portal_invoice_pdf", args=[t + "x", inv.pk])).status_code == 404
    _c2, _p, _s, other = make_data(org_a, "other")
    assert client.get(reverse("billing:portal_invoice_pdf", args=[t, other.pk])).status_code == 404
    invb = _vat_invoice(org_b)
    assert client.get(reverse("billing:portal_invoice_pdf", args=[t, invb.pk])).status_code == 404
    assert ActivityLog.objects.filter(org_id=org_a.id, action="exported", entity_id=inv.pk).exists()


def test_pdf_shows_currency(owner_client, org_a, drawn, settings):
    settings.PAYMENTS_CURRENCY = "SAR"
    inv = _vat_invoice(org_a)
    r = owner_client.get(reverse("billing:invoice_pdf", args=[inv.id]))
    assert r.status_code == 200
    assert f"{inv.amount:,.2f} SAR" in drawn
    assert "Amount (SAR)" in drawn

