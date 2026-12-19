from datetime import date, timedelta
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
from subscriptions.models import Plan

pytestmark = pytest.mark.django_db
D = Decimal


def test_proration_monthly_upgrade_mid_cycle():
    # 30-day period (Jun 1 -> Jul 1), 15 days left
    credit, charge, net = services.compute_proration(
        old_amount=D("30"), old_cycle="monthly", new_amount=D("60"),
        new_cycle="monthly", period_end=date(2026, 7, 1), today=date(2026, 6, 16))
    assert (credit, charge, net) == (D("15.00"), D("30.00"), D("15.00"))


def test_proration_monthly_downgrade_is_credit():
    _, _, net = services.compute_proration(
        old_amount=D("60"), old_cycle="monthly", new_amount=D("30"),
        new_cycle="monthly", period_end=date(2026, 7, 1), today=date(2026, 6, 16))
    assert net == D("-15.00")


def test_proration_yearly_up_and_down():
    # 365-day period ending 2027-01-01, 73 days left -> 1/5
    kw = dict(old_cycle="yearly", new_cycle="yearly",
              period_end=date(2027, 1, 1), today=date(2026, 10, 20))
    assert services.compute_proration(old_amount=D("100"), new_amount=D("600"), **kw)[2] == D("100.00")
    assert services.compute_proration(old_amount=D("600"), new_amount=D("100"), **kw)[2] == D("-100.00")


def test_proration_zero_remaining_and_cycle_switch():
    assert services.compute_proration(
        old_amount=D("10"), old_cycle="monthly", new_amount=D("20"),
        new_cycle="monthly", period_end=date(2026, 7, 1), today=date(2026, 7, 5))[2] == 0
    # monthly -> yearly: only remaining days of a year's price
    credit, charge, _ = services.compute_proration(
        old_amount=D("30"), old_cycle="monthly", new_amount=D("365"),
        new_cycle="yearly", period_end=date(2027, 1, 1), today=date(2026, 12, 17))
    assert credit == D("14.52") and charge == D("15.00")  # 31-day month


def _sub(org, **kw):
    sub = make_subscription(org, status=active_status(), **kw)
    return sub


def test_change_plan_upgrade_creates_adjustment_invoice():
    org, owner = make_org()
    sub = _sub(org)
    due = sub.next_billing_date
    new = Plan.objects.create(organization=org, name="Big", amount=D("40"), billing_cycle="monthly")
    today = date(2026, 1, 30)
    inv, net = services.change_plan(sub, new, user=owner, today=today)
    sub.refresh_from_db()
    assert sub.plan == new and sub.amount == D("40") and sub.next_billing_date == due
    assert inv.invoice_type == "adjustment" and inv.subtotal == net > 0
    log = ActivityLog.objects.get(entity_id=sub.id, action="updated")
    assert log.metadata["proration"]["net"] == str(net)
    # paying the adjustment must not advance the cycle
    mark_invoice_paid(inv)
    sub.refresh_from_db()
    assert sub.next_billing_date == due


def test_change_plan_downgrade_credits_next_renewal():
    org, owner = make_org()
    sub = _sub(org)
    new = Plan.objects.create(organization=org, name="Small", amount=D("5"), billing_cycle="monthly")
    inv, net = services.change_plan(sub, new, user=owner, today=date(2026, 1, 30))
    assert inv is None and net < 0
    sub.refresh_from_db()
    assert sub.credit_balance == -net
    renewal = create_invoice(sub)
    assert renewal.subtotal == D("5") - (-net)
    sub.refresh_from_db()
    assert sub.credit_balance == 0


def test_change_plan_guards():
    org, _ = make_org("a")
    other, _ = make_org("b")
    sub = _sub(org)
    foreign = Plan.objects.create(organization=other, name="X", amount=1, billing_cycle="monthly")
    with pytest.raises(services.SubscriptionError):
        services.change_plan(sub, foreign)
    with pytest.raises(services.SubscriptionError):
        services.change_plan(sub, sub.plan)


def test_cancel_immediately_logs_and_stops_renewal():
    org, owner = make_org()
    sub = _sub(org)
    services.cancel_subscription(sub, reason="too pricey", user=owner)
    sub.refresh_from_db()
    assert sub.status.name == "cancelled" and sub.cancelled_at
    log = ActivityLog.objects.get(action="cancelled")
    assert log.metadata["reason"] == "too pricey"
    assert run_renewals(sub.next_billing_date)["invoices_created"] == 0
    with pytest.raises(services.SubscriptionError):
        services.cancel_subscription(sub)


def test_cancel_at_period_end_honoured_by_renewal():
    org, owner = make_org()
    sub = _sub(org)
    services.cancel_subscription(sub, reason="r", at_period_end=True, user=owner)
    sub.refresh_from_db()
    assert sub.status.name == "active" and sub.cancel_at_period_end
    assert run_renewals(sub.next_billing_date - timedelta(days=1))["subscriptions_cancelled"] == 0
    res = run_renewals(sub.next_billing_date)
    assert res["subscriptions_cancelled"] == 1 and res["invoices_created"] == 0
    sub.refresh_from_db()
    assert sub.status.name == "cancelled" and not Invoice.objects.filter(subscription=sub).exists()
    assert ActivityLog.objects.filter(action="cancelled").count() == 2


def test_undo_scheduled_cancellation():
    org, owner = make_org()
    sub = _sub(org)
    services.cancel_subscription(sub, at_period_end=True)
    services.undo_scheduled_cancellation(sub, user=owner)
    assert run_renewals(sub.next_billing_date)["invoices_created"] == 1


def test_views_cancel_and_change_plan_and_cross_tenant():
    org, owner = make_org("a")
    org_b, owner_b = make_org("b")
    sub = _sub(org)
    new = Plan.objects.create(organization=org, name="Big", amount=D("40"), billing_cycle="monthly")
    c = Client(); c.force_login(owner)
    assert c.get(reverse("subscriptions:cancel_subscription", args=[sub.id])).status_code == 200
    assert c.get(reverse("subscriptions:change_plan", args=[sub.id])).status_code == 200
    c.post(reverse("subscriptions:change_plan", args=[sub.id]), {"plan": new.id})
    sub.refresh_from_db()
    assert sub.plan == new
    c.post(reverse("subscriptions:cancel_subscription", args=[sub.id]),
           {"when": "period_end", "reason": "x"})
    sub.refresh_from_db()
    assert sub.cancel_at_period_end

    cb = Client(); cb.force_login(owner_b)
    cb.post(reverse("subscriptions:cancel_subscription", args=[sub.id]), {"when": "now"})
    cb.post(reverse("subscriptions:change_plan", args=[sub.id]), {"plan": new.id})
    sub.refresh_from_db()
    assert sub.status.name == "active"
