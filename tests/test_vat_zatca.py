import base64
from datetime import date
from decimal import Decimal

import pytest
from django.urls import reverse

from billing.models import Invoice
from billing.services import (
    apply_vat, compute_vat, create_invoice, decode_zatca_qr, zatca_qr_payload,
)


@pytest.mark.parametrize("sub,rate,tax,total", [
    ("100.00", "15", "15.00", "115.00"),
    ("0.10", "15", "0.02", "0.12"),      # 0.015 -> half-up
    ("10.03", "15", "1.50", "11.53"),    # 1.5045
    ("33.33", "15", "5.00", "38.33"),    # 4.9995
    ("100.00", "0", "0.00", "100.00"),
])
def test_compute_vat_rounding(sub, rate, tax, total):
    assert compute_vat(Decimal(sub), Decimal(rate)) == (Decimal(tax), Decimal(total))


def test_default_org_rate_is_15(org_a):
    assert org_a.vat_rate == Decimal("15.00")


def test_create_invoice_stores_tax_lines(data_a, org_a):
    org_a.vat_rate = Decimal("15.00")
    org_a.save()
    inv = create_invoice(data_a[2])
    inv.refresh_from_db()
    assert inv.subtotal + inv.tax_amount == inv.amount == inv.total
    assert inv.vat_rate == Decimal("15.00")


def test_qr_roundtrip(data_a, org_a):
    org_a.seller_name = "شركة اختبار"
    org_a.vat_number = "300000000000003"
    org_a.save()
    inv = Invoice(organization=org_a, due_date=date(2026, 2, 1))
    apply_vat(inv, Decimal("100"))
    inv.save()
    fields = decode_zatca_qr(zatca_qr_payload(inv))
    assert fields[1] == "شركة اختبار"
    assert fields[2] == "300000000000003"
    assert fields[3][:4].isdigit() and "T" in fields[3]
    assert fields[4] == "115.00"
    assert fields[5] == "15.00"
    base64.b64decode(zatca_qr_payload(inv), validate=True)


def test_print_page_shows_number_and_tax(owner_client, org_a, data_a):
    inv = data_a[3]
    apply_vat(inv, Decimal("100"))
    inv.save()
    resp = owner_client.get(reverse("billing:invoice_print", args=[inv.id]))
    html = resp.content.decode()
    assert resp.status_code == 200
    assert inv.display_number in html
    assert "115.00" in html and "15.00" in html and "<svg" in html


def test_print_page_cross_tenant_404(owner_client, data_b):
    resp = owner_client.get(reverse("billing:invoice_print", args=[data_b[3].id]))
    assert resp.status_code == 404


def test_print_requires_login(client, data_a):
    resp = client.get(reverse("billing:invoice_print", args=[data_a[3].id]))
    assert resp.status_code in (302, 403)
