from datetime import date
from decimal import Decimal

import pytest
from django.test import Client
from django.urls import reverse

from activity.models import ActivityLog
from billing.models import Invoice
from billing.services import create_invoice
from common.testing import active_status, make_org, make_subscription
from subscriptions import services
from subscriptions.models import PlanPrice

pytestmark = pytest.mark.django_db


def _reprice(plan, amount):
    plan.amount = Decimal(amount)
    plan.save()


def _sub(org):
    return make_subscription(org, status=active_status())


def test_plan_creates_v1_and_price_change_appends_version():
    org, _ = make_org()
    sub = _sub(org)
    plan = sub.plan
    assert list(plan.price_versions.values_list("version", "amount")) == [(1, Decimal("10.00"))]
    _reprice(plan, "15.00")
    assert plan.price_versions.count() == 2 and plan.current_price.version == 2
    plan.save()  # no change -> no new version
    assert plan.price_versions.count() == 2


def test_price_change_keeps_existing_subscription_and_invoice():
    org, _ = make_org()
    sub = _sub(org)
    inv = create_invoice(sub)
    before = Invoice.objects.get(pk=inv.pk).amount
    _reprice(sub.plan, "25.00")
    sub = type(sub).objects.get(pk=sub.pk)
    assert sub.amount == Decimal("10.00")
    assert Invoice.objects.get(pk=inv.pk).amount == before
    renewal = create_invoice(sub)
    assert renewal.subtotal == Decimal("10.00")


def test_new_subscriber_gets_current_version():
    org, _ = make_org()
    sub = _sub(org)
    _reprice(sub.plan, "25.00")
    from customers.models import Customer
    from subscriptions.models import Subscription
    c = Customer.objects.create(organization=org, name="New")
    new = Subscription.objects.create(organization=org, customer=c, plan=sub.plan,
                                      start_date=date(2026, 1, 15), status=active_status())
    assert new.amount == Decimal("25.00") and new.price_version.version == 2


def test_migration_logged_and_applies_to_next_renewal_only():
    org, owner = make_org()
    sub = _sub(org)
    inv = create_invoice(sub)
    _reprice(sub.plan, "20.00")
    services.migrate_subscription_price(sub, user=owner, ip="1.2.3.4")
    sub = type(sub).objects.get(pk=sub.pk)
    assert sub.amount == Decimal("20.00")
    assert Invoice.objects.get(pk=inv.pk).amount == inv.amount
    nxt = create_invoice(sub)
    assert nxt.subtotal == Decimal("20.00")
    assert nxt.tax_amount == Decimal("3.00") and nxt.amount == Decimal("23.00")
    log = ActivityLog.objects.get(entity_id=sub.id, metadata__price_migration=True)
    assert log.user == owner and ActivityLog.objects.filter(org_id=org.id, pk=log.pk).exists()
    cf = log.metadata["changed_fields"]
    assert cf["amount"] == {"old": "10.00", "new": "20.00"}
    assert cf["price_version"] == {"old": 1, "new": 2}


def test_migrate_current_or_cancelled_rejected():
    org, owner = make_org()
    sub = _sub(org)
    with pytest.raises(services.SubscriptionError):
        services.migrate_subscription_price(sub, user=owner)


def test_plan_change_repins_to_new_plan_version():
    org, _ = make_org()
    sub = _sub(org)
    from subscriptions.models import Plan
    other = Plan.objects.create(organization=org, name="Big", amount=50, billing_cycle="monthly")
    services.change_plan(sub, other, today=date(2026, 1, 20))
    sub = type(sub).objects.get(pk=sub.pk)
    assert sub.price_version.plan_id == other.id and sub.amount == Decimal("50.00")


def _login(user):
    c = Client()
    c.force_login(user)
    return c


def test_views_isolation_and_ui():
    org, owner = make_org("a")
    org2, owner2 = make_org("b")
    sub = _sub(org)
    _reprice(sub.plan, "30.00")
    c = _login(owner)
    r = c.get(reverse("subscriptions:plan_versions", args=[sub.plan.id]))
    assert r.status_code == 200 and b"v2" in r.content and b"Cust" in r.content
    r = c.post(reverse("subscriptions:migrate_price", args=[sub.id]))
    assert r.status_code == 200
    assert type(sub).objects.get(pk=sub.pk).amount == Decimal("30.00")
    # other tenant cannot see or migrate
    c2 = _login(owner2)
    sub2 = _sub(org)
    _reprice(sub2.plan, "40.00")
    assert c2.get(reverse("subscriptions:plan_versions", args=[sub2.plan.id])).status_code != 200 or \
        b"Cust" not in c2.get(reverse("subscriptions:plan_versions", args=[sub2.plan.id])).content
    c2.post(reverse("subscriptions:migrate_price", args=[sub2.id]))
    assert type(sub2).objects.get(pk=sub2.pk).amount == Decimal("10.00")
    assert PlanPrice.objects.for_org(org2).count() == 0


def test_versions_modal_arabic_and_success_note():
    from django.utils import translation
    org, owner = make_org("c")
    sub = _sub(org)
    _reprice(sub.plan, "30.00")
    c = _login(owner)
    with translation.override("ar"):
        r = c.get(reverse("subscriptions:plan_versions", args=[sub.plan.id]))
        assert "إصدارات الأسعار" in r.content.decode()
        r = c.post(reverse("subscriptions:migrate_price", args=[sub.id]))
        body = r.content.decode()
        assert "alert-success" in body and "سيتم نقل" in body
