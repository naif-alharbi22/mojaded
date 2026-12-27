from datetime import date
from decimal import Decimal

import pytest
from django.test import Client
from django.urls import reverse

from activity.models import ActivityLog
from billing.models import Invoice
from billing.renewals import run_renewals
from billing.services import create_invoice, mark_invoice_paid
from common.testing import active_status, make_org, make_subscription
from subscriptions import services
from subscriptions.models import Subscription

pytestmark = pytest.mark.django_db
D = Decimal


def _sub(org, **kw):
    return make_subscription(org, status=active_status(), **kw)


def test_pause_now_and_log():
    org, owner = make_org()
    sub = _sub(org)
    services.pause_subscription(sub, user=owner, today=date(2026, 1, 20))
    sub.refresh_from_db()
    assert sub.status.name == "paused" and sub.paused_at == date(2026, 1, 20)
    log = ActivityLog.objects.get(action="status_changed", entity_id=sub.id)
    assert log.user == owner and str(log.org_id).endswith(str(org.id)) or log.org_id.int == org.id
    assert log.metadata["changed_fields"]["status"] == {"old": "active", "new": "paused"}


def test_pause_guards():
    org, _ = make_org()
    sub = _sub(org)
    with pytest.raises(services.SubscriptionError):
        services.pause_subscription(sub, resume_date=date(2026, 1, 1), today=date(2026, 1, 20))
    services.pause_subscription(sub, today=date(2026, 1, 20))
    with pytest.raises(services.SubscriptionError):
        services.pause_subscription(sub)  # already paused
    with pytest.raises(services.SubscriptionError):
        services.change_plan(sub, sub.plan)


def test_renewal_skips_paused_and_leaves_invoices():
    org, _ = make_org()
    sub = _sub(org)
    old = create_invoice(sub)
    before = (old.pk, old.total, old.subtotal)
    sub.next_billing_date = date(2026, 2, 15)
    sub.save()
    services.pause_subscription(sub, today=date(2026, 2, 1))
    assert run_renewals(date(2026, 3, 20))["invoices_created"] == 0
    assert Invoice.objects.filter(subscription=sub).count() == 1
    old.refresh_from_db()
    assert (old.pk, old.total, old.subtotal) == before


def test_paying_old_invoice_does_not_reactivate_paused():
    org, _ = make_org()
    sub = _sub(org)
    inv = create_invoice(sub)
    services.pause_subscription(sub)
    due = Subscription.objects.get(pk=sub.pk).next_billing_date
    mark_invoice_paid(inv)
    sub.refresh_from_db()
    assert sub.status.name == "paused" and sub.next_billing_date == due


def test_pause_at_period_end_pauses_instead_of_invoicing():
    org, _ = make_org()
    sub = _sub(org)
    services.pause_subscription(sub, at_period_end=True, today=date(2026, 1, 20))
    sub.refresh_from_db()
    assert sub.status.name == "active" and sub.pause_at_period_end
    res = run_renewals(sub.next_billing_date)
    sub.refresh_from_db()
    assert res["invoices_created"] == 0
    assert sub.status.name == "paused" and sub.paused_at == sub.next_billing_date
    assert not Invoice.objects.filter(subscription=sub).exists()


def test_resume_prorates_unused_days_and_numbers_gaplessly():
    org, owner = make_org()
    sub = _sub(org)
    first = create_invoice(sub)  # number 1
    sub.refresh_from_db()
    sub.next_billing_date = date(2026, 7, 1)  # 30-day period Jun 1 -> Jul 1
    sub.save()
    price = sub.amount
    services.pause_subscription(sub, today=date(2026, 6, 16), user=owner)  # 15 days left
    sub, inv = services.resume_subscription(sub, user=owner, today=date(2026, 7, 10))
    sub.refresh_from_db()
    credit = (price * 15 / 30).quantize(D("0.01"))
    assert sub.status.name == "active" and sub.paused_at is None
    assert inv.due_date == date(2026, 7, 10)
    # the credit was issued as a credit note at pause time, so the resume invoice is full
    assert inv.subtotal == price
    assert first.credit_notes.get().subtotal == credit
    assert inv.number == first.number + 1
    log = ActivityLog.objects.filter(action="status_changed", entity_id=sub.id).order_by("-created_at")[0]
    assert log.metadata["changed_fields"]["status"] == {"old": "paused", "new": "active"}
    assert log.metadata["proration_credit"] == "0.00"  # already credited by note at pause
    # no double billing: renewal run on the same day creates nothing more
    assert run_renewals(date(2026, 7, 10))["invoices_created"] == 0
    assert Invoice.objects.filter(subscription=sub, invoice_type="subscription").count() == 2


def test_resume_after_period_end_pause_is_full_price():
    org, _ = make_org()
    sub = _sub(org)
    services.pause_subscription(sub, at_period_end=True)
    run_renewals(sub.next_billing_date)
    sub.refresh_from_db()
    _, inv = services.resume_subscription(sub, today=date(2026, 5, 1))
    assert inv.subtotal == sub.amount


def test_auto_resume_job():
    org, _ = make_org()
    sub = _sub(org)
    services.pause_subscription(sub, resume_date=date(2026, 1, 25), today=date(2026, 1, 20))
    assert run_renewals(date(2026, 1, 24))["subscriptions_resumed"] == 0
    res = run_renewals(date(2026, 1, 25))
    sub.refresh_from_db()
    assert res["subscriptions_resumed"] == 1 and sub.status.name == "active"
    assert Invoice.objects.filter(subscription=sub).count() == 1
    assert run_renewals(date(2026, 1, 25))["subscriptions_resumed"] == 0
    assert Invoice.objects.filter(subscription=sub).count() == 1


def test_resume_clears_scheduled_pause_and_requires_paused():
    org, _ = make_org()
    sub = _sub(org)
    with pytest.raises(services.SubscriptionError):
        services.resume_subscription(sub)
    services.pause_subscription(sub, at_period_end=True)
    services.resume_subscription(sub)
    sub.refresh_from_db()
    assert not sub.pause_at_period_end


def _client(user):
    c = Client()
    c.force_login(user)
    return c


def test_view_pause_resume_and_tenant_isolation():
    org, owner = make_org("a")
    other, other_owner = make_org("b")
    sub = _sub(org)
    url = reverse("subscriptions:pause_subscription", args=[sub.id])
    assert _client(owner).get(url).status_code == 200
    # another tenant cannot touch it
    _client(other_owner).post(url, {"when": "now"})
    sub.refresh_from_db()
    assert sub.status.name == "active"
    _client(owner).post(url, {"when": "now"})
    sub.refresh_from_db()
    assert sub.status.name == "paused"
    _client(owner).post(url, {"action": "resume"})
    sub.refresh_from_db()
    assert sub.status.name == "active"


def test_view_requires_login():
    org, _ = make_org()
    sub = _sub(org)
    url = reverse("subscriptions:pause_subscription", args=[sub.id])
    r = Client().post(url, {"when": "now"})
    sub.refresh_from_db()
    assert r.status_code in (302, 401, 403) and sub.status.name == "active"
