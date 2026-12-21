from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import translation
from django.utils.formats import number_format

pytestmark = pytest.mark.django_db
VALID_VAT = "300000000000003"


@pytest.fixture
def seller(org_a):
    org_a.seller_name, org_a.seller_name_ar = "Acme", "أكمي"
    org_a.vat_number, org_a.commercial_registration, org_a.address = VALID_VAT, "1010123456", "Riyadh St 1"
    org_a.save()
    return org_a


def test_detail_action_buttons_do_not_inherit_hx_select(owner_client, seller, data_a):
    html = owner_client.get(reverse("billing:invoice_detail", args=[data_a[3].id])).content.decode()
    for name in ("billing:payments", "billing:credit_note"):
        url = reverse(name, args=[data_a[3].id])
        tag = html[html.index(f'hx-get="{url}"'):]
        tag = tag[:tag.index(">")]
        assert 'hx-select="unset"' in tag, name


def test_modal_rerender_preserves_iso_dates(owner_client, seller, data_a):
    r = owner_client.post(reverse("billing:new_invoices"), {
        "subscription": data_a[2].id, "invoice_type": "manual", "subtotal": "100.00",
        "vat_treatment": "exempt", "vat_exemption_reason": "",
        "issue_date": "2026-03-01", "due_date": "2026-03-09"})
    html = r.content.decode()
    assert 'value="2026-03-01"' in html and 'value="2026-03-09"' in html


def test_subscription_type_requires_subscription(owner_client, seller, data_a):
    from billing.models import Invoice
    before = Invoice.objects.count()
    r = owner_client.post(reverse("billing:new_invoices"), {
        "invoice_type": "subscription", "subtotal": "100.00",
        "issue_date": "2026-03-01", "due_date": "2026-03-09"})
    assert Invoice.objects.count() == before
    assert "Select a subscription" in r.content.decode()


def test_vat_error_single_message_and_aria(owner_client, org_a):
    r = owner_client.post(reverse("setting:view_settings"), {
        "name": "X", "vat_number": "123", "vat_rate": "15.00", "timezone": "Asia/Riyadh"},
        HTTP_HX_REQUEST="true")
    html = r.content.decode()
    assert 'aria-invalid="true"' in html and 'aria-describedby="vat_number_error"' in html
    assert "data-field-hint" in html and " hidden" in html


@pytest.mark.parametrize("lang", ["ar", "en"])
def test_number_format_is_dot_decimal(lang):
    with translation.override(lang):
        assert number_format(Decimal("120.00"), decimal_pos=2) == "120.00"
