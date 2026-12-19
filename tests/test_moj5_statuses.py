from datetime import date
from decimal import Decimal

import pytest
from django.db import IntegrityError, transaction

from common.testing import make_org, make_subscription
from setting.forms import SubscriptionStatusForm
from subscriptions.forms import NewSubscriptionForm
from subscriptions.models import Plan, Subscription, SubscriptionStatus

pytestmark = pytest.mark.django_db


def test_same_status_name_allowed_in_different_orgs():
    a, _ = make_org("a5")
    b, _ = make_org("b5")
    SubscriptionStatus.objects.create(name="vip", organization=a)
    SubscriptionStatus.objects.create(name="vip", organization=b)


def test_status_name_unique_within_org_and_system():
    a, _ = make_org("a5")
    SubscriptionStatus.objects.create(name="vip", organization=a)
    with pytest.raises(IntegrityError), transaction.atomic():
        SubscriptionStatus.objects.create(name="vip", organization=a)
    SubscriptionStatus.objects.create(name="sys")
    with pytest.raises(IntegrityError), transaction.atomic():
        SubscriptionStatus.objects.create(name="sys")


def test_status_form_validates_name_per_org():
    a, _ = make_org("a5")
    b, _ = make_org("b5")
    SubscriptionStatus.objects.create(name="vip", organization=a)
    assert SubscriptionStatusForm({"name": "vip"}, organization=b).is_valid()
    assert not SubscriptionStatusForm({"name": "VIP"}, organization=a).is_valid()


def test_subscription_form_limits_status_choices_to_org():
    a, _ = make_org("a5")
    b, _ = make_org("b5")
    mine = SubscriptionStatus.objects.create(name="mine", organization=a)
    theirs = SubscriptionStatus.objects.create(name="theirs", organization=b)
    system = SubscriptionStatus.objects.create(name="system")
    form = NewSubscriptionForm(organization=a)
    ids = set(form.fields["status"].queryset.values_list("id", flat=True))
    assert mine.id in ids and system.id in ids and theirs.id not in ids


def test_subscription_form_rejects_foreign_status():
    a, _ = make_org("a5")
    b, _ = make_org("b5")
    sub = make_subscription(a)
    theirs = SubscriptionStatus.objects.create(name="theirs", organization=b)
    form = NewSubscriptionForm(
        {"customer": sub.customer_id, "plan": sub.plan_id, "start_date": "2026-01-01",
         "duration_months": 1, "status": theirs.id},
        organization=a,
    )
    assert not form.is_valid() and "status" in form.errors


def test_amount_and_cycle_come_from_plan():
    a, _ = make_org("a5")
    sub = make_subscription(a, cycle="yearly")
    assert sub.amount == Decimal("10.00") and sub.subscription_type == "yearly"
    assert sub.next_billing_date == date(2027, 1, 15)
    names = {f.name for f in Subscription._meta.get_fields()}
    assert "amount" not in names
    assert "subscription_type" not in {f.name for f in Subscription._meta.get_fields()}


def test_plan_is_required():
    a, _ = make_org("a5")
    sub = make_subscription(a)
    with pytest.raises(IntegrityError), transaction.atomic():
        Subscription.objects.create(
            organization=a, customer=sub.customer, plan=None, start_date=date(2026, 1, 1))
