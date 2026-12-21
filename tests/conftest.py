from datetime import date
from decimal import Decimal

import pytest

from accounts.models import Role, User
from billing.models import Invoice
from customers.models import Customer
from organizations.models import Organization
from subscriptions.models import Plan, Subscription


def make_org(slug):
    owner = User.objects.create_user(f"owner-{slug}", f"{slug}@example.com", "pw-12345")
    org = Organization.objects.create(name=slug, slug=slug, owner=owner, status="active",
                                      seller_name=slug, vat_number="300000000000003")
    owner.organization = org
    owner.save()
    Role.ensure_system_roles(org)
    return org, owner


def make_member(org, role_slug, name):
    user = User.objects.create_user(name, f"{name}@example.com", "pw-12345")
    user.organization = org
    user.role = Role.objects.get(organization=org, slug=role_slug)
    user.save()
    return user


def make_data(org, tag):
    customer = Customer.objects.create(organization=org, name=f"cust-{tag}")
    plan = Plan.objects.create(
        organization=org, name=f"plan-{tag}", amount=Decimal("10.00"), billing_cycle="monthly"
    )
    sub = Subscription.objects.create(
        organization=org, customer=customer, plan=plan,
        start_date=date(2026, 1, 1), next_billing_date=date(2026, 2, 1),
    )
    invoice = Invoice.objects.create(
        organization=org, subscription=sub, amount=Decimal("10.00"), due_date=date(2026, 2, 1)
    )
    return customer, plan, sub, invoice


@pytest.fixture
def org_a(db):
    org, owner = make_org("org-a")
    org.owner_user = owner
    return org


@pytest.fixture
def org_b(db):
    org, owner = make_org("org-b")
    org.owner_user = owner
    return org


@pytest.fixture
def data_a(org_a):
    return make_data(org_a, "a")


@pytest.fixture
def data_b(org_b):
    return make_data(org_b, "b")


@pytest.fixture
def owner_client(client, org_a):
    client.force_login(org_a.owner_user)
    return client


@pytest.fixture
def viewer_client(client, org_a):
    client.force_login(make_member(org_a, "viewer", "viewer-a"))
    return client
