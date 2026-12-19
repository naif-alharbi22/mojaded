from datetime import date
from decimal import Decimal

import pytest
from django.urls import reverse

from activity.models import ActivityLog
from billing.models import Invoice
from billing.services import apply_vat, create_credit_note, decode_zatca_qr, zatca_qr_payload

D = Decimal
pytestmark = pytest.mark.django_db


def make_note(org, amount=None):
    org.seller_name = "شركة اختبار"
    org.vat_number = "300000000000003"
    org.save()
    inv = Invoice(organization=org, due_date=date(2026, 3, 1))
    apply_vat(inv, D("100.00"))
    inv.save()
    return inv, create_credit_note(inv, reason="خطأ / mistake", amount=amount)


def test_print_shows_type_reference_and_exact_amounts(owner_client, org_a):
    inv, note = make_note(org_a, D("57.50"))
    r = owner_client.get(reverse("billing:credit_note_print", args=[note.id]))
    html = r.content.decode()
    assert r.status_code == 200
    assert "381" in html and note.display_number in html
    assert inv.display_number in html  # billing reference
    assert "Tax Credit Note" in html and "إشعار دائن ضريبي" in html
    assert f">{note.amount}<" in html or f"{note.amount}</strong>" in html
    assert str(note.tax_amount) in html and str(note.subtotal) in html
    assert "<svg" in html


def test_qr_matches_stored_note(org_a):
    _, note = make_note(org_a, D("57.50"))
    f = decode_zatca_qr(zatca_qr_payload(note))
    assert f[1] == "شركة اختبار" and f[2] == "300000000000003"
    assert f[4] == f"{note.amount:.2f}" and f[5] == f"{note.tax_amount:.2f}"


def test_print_cross_tenant_404(owner_client, org_b):
    _, note = make_note(org_b)
    r = owner_client.get(reverse("billing:credit_note_print", args=[note.id]))
    assert r.status_code == 404


def test_print_is_read_only_no_activity(owner_client, org_a):
    _, note = make_note(org_a)
    before = ActivityLog.objects.filter(org_id=org_a.id).count()
    owner_client.get(reverse("billing:credit_note_print", args=[note.id]))
    assert ActivityLog.objects.filter(org_id=org_a.id).count() == before
