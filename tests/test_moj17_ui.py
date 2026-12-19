from datetime import date

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from common.testing import make_org, make_subscription
from subscriptions.models import SubscriptionStatus

pytestmark = pytest.mark.django_db


def _get(owner, url, **kw):
    c = Client()
    c.force_login(owner)
    return c.get(url, **kw)


def test_badge_class_follows_status():
    org, _ = make_org("u1")
    sub = make_subscription(org, status=SubscriptionStatus.objects.create(name="cancelled", organization=org))
    assert sub.status_badge_class == "badge-ghost"
    sub.status = SubscriptionStatus.objects.create(name="past_due", organization=org)
    assert sub.status_badge_class == "badge-error"
    sub.status = None
    assert sub.status_badge_class == "badge-ghost"


def test_end_date_is_real_end():
    org, _ = make_org("u2")
    sub = make_subscription(org)
    assert sub.end_date is None
    sub.cancel_at_period_end = True
    sub.next_billing_date = date(2026, 3, 1)
    assert sub.end_date == date(2026, 3, 1)
    sub.cancelled_at = timezone.now()
    assert sub.end_date == timezone.localdate()


def test_subscriptions_page_renders_and_filters_by_status_id():
    org, owner = make_org("u3")
    st = SubscriptionStatus.objects.create(name="cancelled", organization=org)
    make_subscription(org, status=st)
    html = _get(owner, reverse("subscriptions:subscriptions")).content.decode()
    assert 'colspan="9"' not in html or "لا توجد" in html
    assert "badge-ghost" in html and "badge-success" not in html
    assert 'id="tbody-subscriptions"' in html
    assert _get(owner, reverse("subscriptions:subscriptions"), data={"status": st.id}).status_code == 200
    assert _get(owner, reverse("subscriptions:subscriptions"), data={"status": "active"}).status_code == 200


def test_status_filter_options_are_tenant_scoped():
    a, owner_a = make_org("u4a")
    b, _ = make_org("u4b")
    SubscriptionStatus.objects.create(name="secret-b", organization=b)
    html = _get(owner_a, reverse("subscriptions:subscriptions")).content.decode()
    assert "secret-b" not in html


def test_invoices_page_unique_tbody_id():
    org, owner = make_org("u5")
    html = _get(owner, reverse("billing:billing")).content.decode()
    assert 'id="tbody-invoices"' in html and 'id="tbody"' not in html


def test_icon_buttons_have_aria_labels():
    org, owner = make_org("u6")
    make_subscription(org)
    html = _get(owner, reverse("subscriptions:subscriptions")).content.decode()
    assert html.count("aria-label=") >= 5


def test_login_error_is_announced_and_contrast_raised():
    c = Client()
    html = c.post(reverse("login"), {"username": "x", "password": "y"}).content.decode()
    assert 'role="alert"' in html and 'aria-invalid="true"' in html
    assert "#3a5244" not in html


def test_dashboard_has_no_dead_link_and_hides_emoji():
    org, owner = make_org("u7")
    html = _get(owner, reverse("dashboard:dashboard")).content.decode()
    assert "عرض الكل" not in html
    assert 'aria-hidden="true">👋' in html
