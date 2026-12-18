"""Every tenant-scoped model/endpoint must not leak across organizations."""
import pytest
from django.urls import reverse

from billing.models import Invoice
from customers.models import Customer
from subscriptions.models import Plan, Subscription


@pytest.mark.parametrize("model", [Customer, Plan, Subscription, Invoice])
def test_for_org_scopes_queryset(model, org_a, org_b, data_a, data_b):
    ids_a = set(model.objects.for_org(org_a).values_list("id", flat=True))
    ids_b = set(model.objects.for_org(org_b).values_list("id", flat=True))
    assert ids_a and ids_b
    assert not ids_a & ids_b


@pytest.mark.parametrize("name,marker", [
    ("customers:customers", "cust-"),
    ("billing:billing", None),
    ("subscriptions:subscriptions", "cust-"),
    ("subscriptions:plans", "plan-"),
])
def test_list_pages_hide_other_org_data(owner_client, data_a, data_b, name, marker):
    resp = owner_client.get(reverse(name))
    assert resp.status_code == 200
    html = resp.content.decode()
    if marker:
        assert f"{marker}b" not in html
        assert f"{marker}a" in html


def test_cannot_edit_other_org_customer(owner_client, data_a, data_b):
    customer_b = data_b[0]
    resp = owner_client.post(
        reverse("customers:edit_customer", args=[customer_b.id]), {"name": "hacked"}
    )
    customer_b.refresh_from_db()
    assert customer_b.name == "cust-b"
    assert resp.status_code == 200  # permission-denied page, no change


def test_cannot_delete_other_org_customer(owner_client, data_a, data_b):
    customer_b = data_b[0]
    owner_client.delete(reverse("customers:delete_customer", args=[customer_b.id]))
    assert Customer.objects.filter(id=customer_b.id).exists()


def test_cannot_edit_other_org_invoice(owner_client, data_a, data_b):
    invoice_b = data_b[3]
    owner_client.post(
        reverse("billing:edit_invoice", args=[invoice_b.id]),
        {"amount": "999", "due_date": "2026-03-01", "issue_date": "2026-03-01",
         "status": "paid", "invoice_type": "manual"},
    )
    invoice_b.refresh_from_db()
    assert str(invoice_b.amount) == "10.00"
    assert invoice_b.status == "pending"


def test_cannot_delete_other_org_subscription(owner_client, data_a, data_b):
    sub_b = data_b[2]
    owner_client.post(reverse("subscriptions:delete_subscription", args=[sub_b.id]))
    owner_client.delete(reverse("subscriptions:delete_subscription", args=[sub_b.id]))
    assert Subscription.objects.filter(id=sub_b.id).exists()


def test_cannot_delete_other_org_user(owner_client, org_b):
    from accounts.models import User
    owner_client.delete(reverse("setting:delete_user", args=[org_b.owner_user.id]))
    owner_client.post(reverse("setting:delete_user", args=[org_b.owner_user.id]))
    assert User.objects.filter(id=org_b.owner_user.id).exists()
