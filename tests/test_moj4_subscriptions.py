from datetime import date

import pytest
from django.test import Client

from common.testing import active_status, make_org, make_subscription
from subscriptions.models import SubscriptionStatus

pytestmark = pytest.mark.django_db


def test_edit_subscription_get_renders_with_status_choices():
    org, owner = make_org()
    active_status()
    sub = make_subscription(org)
    c = Client(); c.force_login(owner)
    from django.urls import reverse
    url = reverse("subscriptions:edit_subscription", args=[sub.id])
    r = c.get(url)
    assert r.status_code == 200
    assert "active" in [s.name for s in r.context["status_choices"]]


def test_edit_subscription_other_org_not_exposed():
    org_a, owner_a = make_org("a")
    org_b, _ = make_org("b")
    sub_b = make_subscription(org_b)
    from django.urls import reverse
    c = Client(); c.force_login(owner_a)
    r = c.get(reverse("subscriptions:edit_subscription", args=[sub_b.id]))
    assert "form" not in (r.context or {})


def test_save_does_not_clobber_advanced_next_billing_date():
    org, _ = make_org()
    sub = make_subscription(org)
    sub.next_billing_date = date(2026, 6, 1)
    sub.save()
    sub.refresh_from_db()
    assert sub.next_billing_date == date(2026, 6, 1)


def test_save_recomputes_when_schedule_changes():
    org, _ = make_org()
    sub = make_subscription(org)
    sub.duration_months = 3
    sub.save()
    assert sub.next_billing_date == date(2026, 4, 15)
