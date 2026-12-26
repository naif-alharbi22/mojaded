from datetime import date
from decimal import Decimal

import pytest
from django.urls import reverse

from activity.models import ActivityLog
from billing import portal
from billing.models import CreditNote, Invoice
from billing.renewals import run_renewals
from subscriptions.models import Plan, Subscription, SubscriptionStatus
from subscriptions.services import (
    SubscriptionError, compute_proration, is_upgrade, request_plan_change,
)

from .conftest import make_data

pytestmark = pytest.mark.django_db
D = Decimal


def _setup(org, tag="one"):
    customer, plan, sub, inv = make_data(org, tag)
    sub.status = SubscriptionStatus.objects.get_or_create(name="active", organization=org)[0]
    sub.save()
    big = Plan.objects.create(organization=org, name=f"big-{tag}", amount=D("40.00"), billing_cycle="monthly")
    small = Plan.objects.create(organization=org, name=f"small-{tag}", amount=D("5.00"), billing_cycle="monthly")
    return customer, plan, sub, inv, big, small


def _url(token, sub):
    return reverse("billing:portal_change_plan", args=[token, sub.pk])


def test_proration_partial_period_rounds_to_2dp():
    # 31-day month, 10 days left: 10.00*10/31 = 3.2258 -> 3.23 ; 40.00*10/31 = 12.9032 -> 12.90
    credit, charge, net = compute_proration(
        old_amount=D("10.00"), old_cycle="monthly", new_amount=D("40.00"), new_cycle="monthly",
        period_end=date(2026, 2, 1), today=date(2026, 1, 22))
    assert (credit, charge, net) == (D("3.23"), D("12.90"), D("9.67"))


def test_is_upgrade_compares_monthly_equivalent(org_a):
    _c, plan, _s, _i, big, small = _setup(org_a)
    yearly = Plan.objects.create(organization=org_a, name="y", amount=D("60.00"), billing_cycle="yearly")
    assert is_upgrade(plan, big) and not is_upgrade(plan, small)
    assert not is_upgrade(plan, yearly)  # 5/month equivalent


def test_upgrade_immediate_vat_correct_prior_invoice_untouched(client, org_a):
    customer, plan, sub, inv, big, _ = _setup(org_a)
    before = Invoice.objects.get(pk=inv.pk).amount
    result = request_plan_change(sub, big, today=date(2026, 1, 22))
    assert result == "upgraded"
    sub.refresh_from_db()
    assert sub.plan_id == big.id and sub.next_billing_date == date(2026, 2, 1)
    adj = Invoice.objects.get(subscription=sub, invoice_type="adjustment")
    assert adj.subtotal == D("9.67") and adj.tax_amount == D("1.45") and adj.amount == D("11.12")
    assert Invoice.objects.get(pk=inv.pk).amount == before
    log = ActivityLog.objects.filter(org_id=org_a.id, action="updated", entity_id=sub.id).latest("created_at")
    assert log.metadata["changed_fields"]["plan"]["new"] == big.name and log.metadata["portal"]


def test_upgrade_with_net_credit_issues_credit_note(org_a):
    customer, plan, sub, inv, *_ = _setup(org_a)
    yearly = Plan.objects.create(organization=org_a, name="y", amount=D("100.00"), billing_cycle="yearly")
    sub.plan = yearly
    sub.next_billing_date = date(2027, 1, 1)
    sub.save()
    inv.amount = D("115.00")
    inv.subtotal = D("100.00")
    inv.tax_amount = D("15.00")
    inv.vat_rate = D("15")
    inv.status = "paid"
    inv.save()
    cheap_monthly_up = Plan.objects.create(organization=org_a, name="m", amount=D("20.00"), billing_cycle="monthly")
    assert is_upgrade(yearly, cheap_monthly_up)
    request_plan_change(sub, cheap_monthly_up, today=date(2026, 1, 2))
    note = CreditNote.objects.get(invoice=inv)
    assert note.amount > 0 and Invoice.objects.get(pk=inv.pk).amount == D("115.00")
    sub.refresh_from_db()
    assert sub.credit_balance == 0


def test_downgrade_scheduled_then_applied_at_renewal(org_a):
    customer, plan, sub, inv, big, small = _setup(org_a)
    inv.invoice_type = "adjustment"
    inv.save()
    assert request_plan_change(sub, small, today=date(2026, 1, 22)) == "scheduled"
    sub.refresh_from_db()
    assert sub.plan_id == plan.id and sub.pending_plan_id == small.id
    assert not Invoice.objects.filter(invoice_type="adjustment").exclude(pk=inv.pk).exists()
    run_renewals(today=date(2026, 2, 1))
    sub.refresh_from_db()
    assert sub.plan_id == small.id and sub.pending_plan_id is None
    renewal = Invoice.objects.filter(subscription=sub, invoice_type="subscription").get()
    assert renewal.subtotal == D("5.00")


def test_choosing_current_plan_clears_pending(org_a):
    _c, plan, sub, _i, _big, small = _setup(org_a)
    request_plan_change(sub, small)
    assert request_plan_change(sub, plan) == "cleared"
    sub.refresh_from_db()
    assert sub.pending_plan_id is None


def test_failure_is_logged(org_a):
    _c, plan, sub, *_ = _setup(org_a)
    with pytest.raises(SubscriptionError):
        request_plan_change(sub, plan, ip="1.2.3.4")
    log = ActivityLog.objects.get(org_id=org_a.id, action="failed", entity_id=sub.id)
    assert log.metadata["attempted"] == "plan_change" and log.ip_address == "1.2.3.4"


def test_view_upgrade_and_page_strings(client, org_a):
    customer, plan, sub, inv, big, small = _setup(org_a)
    t = portal.issue_link(customer, None)
    r = client.get(reverse("billing:portal_home", args=[t]))
    assert big.name in r.content.decode() and small.name in r.content.decode()
    r = client.post(_url(t, sub), {"plan": big.pk})
    assert r.status_code == 302 and r["Location"].endswith("?plan=upgraded")
    sub.refresh_from_db()
    assert sub.plan_id == big.id


def test_view_cross_tenant_and_cross_customer_denied(client, org_a, org_b):
    c1, plan1, sub1, _i1, big1, _s1 = _setup(org_a, "one")
    _c2, _p2, sub2, *_ = _setup(org_a, "two")
    _cb, _pb, subb, _ib, bigb, _sb = _setup(org_b, "b")
    t = portal.issue_link(c1, None)
    assert client.post(_url(t, sub2), {"plan": big1.pk}).status_code == 404
    assert client.post(_url(t, subb), {"plan": big1.pk}).status_code == 404
    # plan from another organization is refused and logged
    r = client.post(_url(t, sub1), {"plan": bigb.pk})
    assert r["Location"].endswith("?plan=error")
    sub1.refresh_from_db()
    assert sub1.plan_id == plan1.id
    assert ActivityLog.objects.filter(org_id=org_a.id, action="failed", entity_id=sub1.id).exists()
    assert client.get(_url(t, sub1)).status_code == 405
    assert client.post(_url(t + "x", sub1), {"plan": big1.pk}).status_code == 404


def test_arabic_strings(client, org_a):
    customer, *_ = _setup(org_a)
    t = portal.issue_link(customer, None)
    r = client.get(reverse("billing:portal_home", args=[t]), HTTP_ACCEPT_LANGUAGE="ar")
    body = r.content.decode()
    assert "Change plan" not in body
