from datetime import date

from accounts.models import User
from customers.models import Customer
from organizations.models import Organization
from subscriptions.models import Plan, Subscription, SubscriptionStatus


def make_org(slug="acme", status="active"):
    owner = User.objects.create_user(username=f"owner-{slug}", password="x")
    org = Organization.objects.create(name=slug, slug=slug, owner=owner, status=status)
    owner.organization = org
    owner.save()
    return org, owner


def make_subscription(org, cycle="monthly", start=date(2026, 1, 15), status=None):
    customer = Customer.objects.create(organization=org, name="Cust")
    plan = Plan.objects.create(organization=org, name="P", amount=10, billing_cycle=cycle)
    return Subscription.objects.create(
        organization=org, customer=customer, plan=plan, amount=10,
        subscription_type=cycle, start_date=start, status=status,
    )


def active_status():
    return SubscriptionStatus.objects.get_or_create(name="active")[0]
