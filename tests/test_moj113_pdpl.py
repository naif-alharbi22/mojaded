import csv
import io
import json
import uuid
from datetime import date
from decimal import Decimal

import pytest
from django.urls import reverse

from activity.models import ActivityLog
from billing.models import CreditNote, Invoice, Payment, PaymentMethod
from billing.models import ImmutableRecordError
from customers import privacy
from customers.models import Customer
from subscriptions.models import Plan, Subscription, SubscriptionStatus
from tests.conftest import make_data, make_member, make_org

pytestmark = pytest.mark.django_db
D = Decimal


def rich(org, tag="a", status="paid"):
    c, plan, sub, inv = make_data(org, tag)
    c.name, c.email, c.phone = "Sara Ahmed", "sara@example.com", "0551234567"
    c.vat_number, c.street = "300000000000003", "King Rd"
    c.save()
    sub.note = "call her at home"
    st = SubscriptionStatus.objects.get_or_create(name="active")[0]
    sub.status = st
    sub.save()
    Invoice.objects.filter(pk=inv.pk)  # manager ok
    inv.status = status
    inv.save()
    Payment.objects.create(organization=org, invoice=inv, amount=D("10.00"))
    cn = CreditNote.objects.create(organization=org, invoice=inv, number=1, reason="r",
                                   subtotal=D("5.00"), amount=D("5.00"))
    PaymentMethod.objects.create(organization=org, customer=c, provider="fake", token="tok_secret",
                                 last4="4242", exp_month=12, exp_year=2099, is_default=True)
    return c, sub, inv, cn


def test_export_contains_everything_and_no_token(org_a):
    c, sub, inv, cn = rich(org_a)
    data = privacy.export_customer(c, user=org_a.owner_user)
    assert data["customer"]["email"] == "sara@example.com"
    assert len(data["subscriptions"]) == 1 and len(data["invoices"]) == 1
    assert len(data["credit_notes"]) == 1 and len(data["payments"]) == 1
    assert data["payment_methods"][0]["last4"] == "4242"
    assert "tok_secret" not in privacy.export_json(data)
    rows = list(csv.reader(io.StringIO(privacy.export_csv(data))))
    assert {r[0] for r in rows[1:]} >= {"customer", "invoices", "credit_notes", "payments"}


def test_export_is_tenant_scoped(org_a, org_b):
    rich(org_a, "a")
    cb, *_ = rich(org_b, "b")
    data = privacy.build_export(Customer.objects.get(organization=org_a))
    blob = privacy.export_json(data)
    assert len(data["invoices"]) == 1
    assert {i["organization_id"] for i in data["invoices"]} == {org_a.pk}
    assert blob.count("org-b") == 0


def test_anonymise_keeps_fiscal_documents(org_a):
    c, sub, inv, cn = rich(org_a)
    before = (Invoice.objects.get(pk=inv.pk).amount, CreditNote.objects.get(pk=cn.pk).amount)
    privacy.anonymise_customer(c, user=org_a.owner_user)
    c.refresh_from_db()
    assert c.name.startswith("Anonymised") and c.email is None and c.phone is None
    assert c.anonymised_at and c.legal_name == "Sara Ahmed"
    assert c.fiscal_name == "Sara Ahmed"  # printed on documents
    assert Invoice.objects.filter(pk=inv.pk).count() == 1
    assert CreditNote.objects.filter(pk=cn.pk).count() == 1
    assert before == (Invoice.objects.get(pk=inv.pk).amount, CreditNote.objects.get(pk=cn.pk).amount)
    assert Invoice.objects.get(pk=inv.pk).status == "paid"
    assert c.vat_number == "300000000000003"  # retained buyer identity
    with pytest.raises(ImmutableRecordError):
        Invoice.objects.get(pk=inv.pk).delete()


def test_anonymise_cancels_subscriptions_cards_and_notes(org_a):
    c, sub, inv, cn = rich(org_a)
    privacy.anonymise_customer(c, user=org_a.owner_user)
    sub.refresh_from_db()
    assert sub.status.name == "cancelled" and sub.note == ""
    assert PaymentMethod.objects.get(customer=c).removed_at is not None


def test_no_invoices_means_full_erasure(org_a):
    c = Customer.objects.create(organization=org_a, name="Bob", email="b@x.com", street="s",
                                vat_number="300000000000003")
    privacy.anonymise_customer(c, user=org_a.owner_user)
    c.refresh_from_db()
    assert c.legal_name == "" and c.street == "" and c.vat_number == ""


def test_blocked_with_unpaid_invoice(org_a):
    c, sub, inv, cn = rich(org_a, status="pending")
    assert privacy.retention_info(c)["blocked"]
    with pytest.raises(privacy.PrivacyError):
        privacy.anonymise_customer(c, user=org_a.owner_user)
    c.refresh_from_db()
    assert c.name == "Sara Ahmed" and c.anonymised_at is None


def test_twice_is_rejected(org_a):
    c, *_ = rich(org_a)
    privacy.anonymise_customer(c, user=org_a.owner_user)
    with pytest.raises(privacy.PrivacyError):
        privacy.anonymise_customer(c, user=org_a.owner_user)


def test_activity_log_actor_before_after(org_a):
    c, *_ = rich(org_a)
    privacy.export_customer(c, user=org_a.owner_user, ip="1.2.3.4")
    privacy.anonymise_customer(c, user=org_a.owner_user, ip="1.2.3.4")
    logs = ActivityLog.objects.filter(org_id=org_a.pk, entity_id=uuid.UUID(int=c.pk), 
                                      metadata__pdpl=True)
    exp = logs.get(action="exported")
    an = logs.get(metadata__request="pdpl_anonymise")
    assert exp.user == org_a.owner_user and an.user == org_a.owner_user
    assert an.metadata["state_before"]["name"] == "S***"
    assert an.metadata["state_after"]["name"].startswith("Anonymised")
    assert "Sara" not in json.dumps(an.metadata) and "sara@" not in json.dumps(an.metadata)


def test_admin_only(org_a, client):
    c, *_ = rich(org_a)
    for slug in ("manager", "viewer"):
        u = make_member(org_a, slug, f"u-{slug}")
        assert not privacy.can_manage_privacy(u)
        with pytest.raises(privacy.PrivacyError):
            privacy.anonymise_customer(c, user=u)
        client.force_login(u)
        assert client.get(reverse("customers:export_customer", args=[c.pk])).status_code == 404
        assert client.post(reverse("customers:anonymise_customer", args=[c.pk])).status_code == 404
    admin = make_member(org_a, "admin", "u-admin")
    assert privacy.can_manage_privacy(admin)
    client.force_login(admin)
    assert client.get(reverse("customers:export_customer", args=[c.pk])).status_code == 200


def test_views_export_formats_and_anonymise(org_a, client):
    c, *_ = rich(org_a)
    client.force_login(org_a.owner_user)
    r = client.get(reverse("customers:export_customer", args=[c.pk]))
    assert r["Content-Type"] == "application/json" and json.loads(r.content)["customer"]["id"] == c.pk
    r = client.get(reverse("customers:export_customer", args=[c.pk]) + "?format=csv")
    assert r["Content-Type"].startswith("text/csv")
    r = client.post(reverse("customers:anonymise_customer", args=[c.pk]))
    assert r.status_code == 200
    c.refresh_from_db()
    assert c.anonymised_at


def test_views_blocked_message(org_a, client):
    c, *_ = rich(org_a, status="pending")
    client.force_login(org_a.owner_user)
    r = client.post(reverse("customers:anonymise_customer", args=[c.pk]))
    body = r.content.decode()
    assert "unpaid invoices" in body or "فواتير غير مسددة" in body
    c.refresh_from_db()
    assert c.anonymised_at is None


def test_cross_tenant(org_a, org_b, client):
    cb, *_ = rich(org_b, "b")
    with pytest.raises(privacy.PrivacyError):
        privacy.anonymise_customer(cb, user=org_a.owner_user)
    with pytest.raises(privacy.PrivacyError):
        privacy.export_customer(cb, user=org_a.owner_user)
    client.force_login(org_a.owner_user)
    assert client.get(reverse("customers:export_customer", args=[cb.pk])).status_code == 404
    assert client.post(reverse("customers:anonymise_customer", args=[cb.pk])).status_code == 404
    cb.refresh_from_db()
    assert cb.anonymised_at is None


def test_zatca_xml_keeps_legal_name(org_a):
    c, sub, inv, cn = rich(org_a)
    privacy.anonymise_customer(c, user=org_a.owner_user)
    from billing.zatca import build_xml
    xml = build_xml(Invoice.objects.get(pk=inv.pk), uuid="u", icv=1, pih="p", standard=True)
    assert "Sara Ahmed" in xml and "Anonymised" not in xml


def test_ui_buttons_admin_only_ar_en(org_a, client):
    rich(org_a)
    client.force_login(org_a.owner_user)
    html = client.get(reverse("customers:customers")).content.decode()
    assert "export-customer" in html and "anonymise-customer" in html
    client.force_login(make_member(org_a, "manager", "mgr"))
    html = client.get(reverse("customers:customers")).content.decode()
    assert "export-customer" not in html and "anonymise-customer" not in html
