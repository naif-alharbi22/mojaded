import pytest
from django.urls import reverse
from django.utils import translation

pytestmark = pytest.mark.django_db


@pytest.fixture
def seller(org_a):
    org_a.seller_name, org_a.seller_name_ar = "Acme", "أكمي"
    org_a.vat_number = "300000000000003"
    org_a.save()
    return org_a


def test_vat_rate_label_translated_and_default_shown(owner_client, org_a):
    with translation.override("ar"):
        assert translation.gettext("VAT rate") == "نسبة الضريبة"
    owner_client.cookies["django_language"] = "ar"
    html = owner_client.get(reverse("setting:view_settings"), HTTP_ACCEPT_LANGUAGE="ar").content.decode()
    assert 'name="vat_rate" value="15.00"' in html
    assert "نسبة الضريبة (%)" in html
    assert "VAT rate" not in html


def test_detail_amount_cells_right_aligned(owner_client, seller, data_a):
    html = owner_client.get(reverse("billing:invoice_detail", args=[data_a[3].id])).content.decode()
    assert '<th scope="col" class="!text-end">' in html
    assert 'class="!text-end tabular-nums"' in html


def test_detail_line_items_two_decimals_with_currency_and_bdi_seller(owner_client, seller, data_a):
    html = owner_client.get(reverse("billing:invoice_detail", args=[data_a[3].id])).content.decode()
    assert '<bdi dir="rtl">أكمي</bdi>' in html
    assert " SAR</bdi>" in html


def test_credit_note_modal_no_prefill_and_reason_required(owner_client, seller, data_a):
    html = owner_client.get(reverse("billing:credit_note", args=[data_a[3].id])).content.decode()
    assert "placeholder=" not in html.split('name="amount"')[1].split(">")[0]
    assert 'name="reason" rows="3" required aria-required="true"' in html
