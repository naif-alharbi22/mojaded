import pytest
from django.core.exceptions import ValidationError
from django.utils import translation

from activity.models import ActivityLog
from billing.services import SellerDetailsError, create_invoice
from common.validators import validate_saudi_vat
from customers.forms import CustomerForm
from organizations.models import Organization
from setting.forms import OrganizationForm

BAD = [
    "30000000000003",       # 14 digits
    "3000000000000003",     # 16 digits
    "400000000000003",      # wrong first digit
    "300000000000004",      # wrong last digit
    "30000000000000a",      # non-digit
    "300000000000003 ",     # trailing whitespace
    " 300000000000003",
    "3000 0000 0000 03",
    "٣٠٠٠٠٠٠٠٠٠٠٠٠٠٣",     # Arabic-Indic digits
    "3" + "٠" * 13 + "3",   # ASCII 3 at ends, Arabic-Indic zeros in the middle
]


def test_validator_accepts_valid_and_blank():
    validate_saudi_vat("300000000000003")
    validate_saudi_vat("")


@pytest.mark.parametrize("bad", BAD)
def test_validator_rejects(bad):
    with pytest.raises(ValidationError):
        validate_saudi_vat(bad)


def test_validator_message_arabic():
    with translation.override("ar"):
        with pytest.raises(ValidationError) as e:
            validate_saudi_vat("123")
        assert "15 رقمًا" in str(e.value.messages[0])


@pytest.mark.parametrize("bad", BAD[:5])
def test_customer_form_rejects(bad):
    f = CustomerForm({"name": "x", "vat_number": bad, "street": "s", "building_number": "1",
                      "city": "c", "postal_code": "12345", "country": "SA"})
    assert not f.is_valid() and "vat_number" in f.errors


def test_org_form_rejects_and_accepts():
    base = {"name": "X", "vat_rate": "15.00", "timezone": "Asia/Riyadh"}
    assert "vat_number" in OrganizationForm({**base, "vat_number": "300000000000004"}).errors
    assert "vat_number" not in OrganizationForm({**base, "vat_number": "300000000000003"}).errors


def test_issue_blocked_on_invalid_seller_vat_isolated(org_a, org_b, data_a):
    Organization.objects.filter(pk=org_a.pk).update(vat_number="400000000000003")
    org_a.refresh_from_db()
    with pytest.raises(SellerDetailsError):
        create_invoice(data_a[2])
    # tenant isolation: org_b's activity untouched
    assert not ActivityLog.objects.filter(org_id=org_b.id, action="failed").exists()


def test_view_issue_blocked_logged_for_invalid_vat(owner_client, org_a, data_a):
    from django.urls import reverse
    from billing.models import Invoice
    Organization.objects.filter(pk=org_a.pk).update(seller_name="Seller", vat_number="300000000000004")
    before = Invoice.objects.count()
    owner_client.post(reverse("billing:new_invoices"), {
        "subscription": data_a[2].id, "invoice_type": "manual", "subtotal": "10.00",
        "issue_date": "2026-01-01", "due_date": "2026-01-02"})
    assert Invoice.objects.count() == before
    assert ActivityLog.objects.filter(org_id=org_a.id, action="failed").exists()
