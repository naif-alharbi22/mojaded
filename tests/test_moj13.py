from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse

from billing.models import Invoice
from billing.renewals import run_renewals
from common.testing import make_org
from customers.models import Customer
from subscriptions import services
from subscriptions.models import Coupon, Plan, Subscription

pytestmark = pytest.mark.django_db
D = Decimal
TODAY = date(2026, 3, 1)


def _sub(org, trial_days=0, amount=D("100.00"), start=TODAY):
    customer = Customer.objects.create(organization=org, name="C")
    plan = Plan.objects.create(organization=org, name="P", amount=amount,
                               billing_cycle="monthly", trial_days=trial_days)
    sub = Subscription.objects.create(organization=org, customer=customer, plan=plan,
                                      amount=amount, start_date=start)
    return services.apply_plan_trial(sub)


def _coupon(org, **kw):
    kw.setdefault("code", "save10")
    kw.setdefault("discount_type", "percent")
    kw.setdefault("value", D("10"))
    return Coupon.objects.create(organization=org, **kw)


# ── trials ──
def test_trial_sets_end_status_and_no_invoice():
    org, _ = make_org()
    sub = _sub(org, trial_days=14)
    assert sub.trial_end == TODAY + timedelta(days=14)
    assert sub.status.name == "trialing"
    assert sub.next_billing_date == sub.trial_end
    run_renewals(today=TODAY + timedelta(days=13))
    assert not Invoice.objects.filter(subscription=sub).exists()


def test_no_trial_without_trial_days():
    org, _ = make_org()
    sub = _sub(org)
    assert sub.trial_end is None


def test_trial_converts_to_active_with_invoice():
    org, _ = make_org()
    sub = _sub(org, trial_days=14)
    result = run_renewals(today=sub.trial_end)
    sub.refresh_from_db()
    assert result["trials_converted"] == 1
    assert sub.status.name == "active"
    inv = Invoice.objects.get(subscription=sub)
    assert inv.subtotal == D("100.00") and inv.due_date == sub.trial_end
    run_renewals(today=sub.trial_end)  # idempotent
    assert Invoice.objects.filter(subscription=sub).count() == 1


def test_convert_trial_rejects_non_trial():
    org, _ = make_org()
    sub = _sub(org)
    with pytest.raises(services.SubscriptionError):
        services.convert_trial(sub)


def test_cancel_at_period_end_during_trial_does_not_bill():
    org, _ = make_org()
    sub = _sub(org, trial_days=7)
    services.cancel_subscription(sub, at_period_end=True)
    run_renewals(today=sub.trial_end)
    sub.refresh_from_db()
    assert sub.status.name == "cancelled"
    assert not Invoice.objects.filter(subscription=sub).exists()


# ── coupons ──
def test_coupon_percent_and_fixed_discount():
    org, _ = make_org()
    assert _coupon(org).discount_for(D("200")) == D("20.00")
    fixed = _coupon(org, code="F", discount_type="fixed", value=D("500"))
    assert fixed.discount_for(D("200")) == D("200.00")  # capped


def test_coupon_validation_errors():
    org, _ = make_org()
    other, _ = make_org("other")
    _coupon(org, code="old", valid_until=TODAY - timedelta(days=1))
    _coupon(org, code="future", valid_from=TODAY + timedelta(days=1))
    _coupon(org, code="off", is_active=False)
    _coupon(org, code="full", max_redemptions=1, times_redeemed=1)
    _coupon(other, code="theirs")
    for code in ("old", "future", "off", "full", "theirs", "nope"):
        with pytest.raises(services.CouponError):
            services.validate_coupon(org, code, today=TODAY)
    _coupon(org, code="ok")
    assert services.validate_coupon(org, " OK ", today=TODAY).code == "OK"


def test_apply_coupon_counts_redemption_and_discounts_invoice():
    org, _ = make_org()
    sub = _sub(org)
    coupon = _coupon(org, max_redemptions=1)
    services.apply_coupon(sub, "SAVE10", today=TODAY)
    coupon.refresh_from_db()
    assert coupon.times_redeemed == 1
    from billing.services import create_invoice
    inv = create_invoice(sub)
    assert inv.discount_amount == D("10.00") and inv.coupon_code == "SAVE10"
    assert inv.subtotal == D("90.00") and inv.amount == D("103.50")  # 90 + 15% VAT
    # exhausted for another subscription
    sub2 = _sub(org)
    with pytest.raises(services.CouponError):
        services.apply_coupon(sub2, "SAVE10", today=TODAY)


def test_apply_coupon_from_other_org_rejected():
    org, _ = make_org()
    other, _ = make_org("other")
    _coupon(other, code="theirs")
    with pytest.raises(services.CouponError):
        services.apply_coupon(_sub(org), "theirs", today=TODAY)


def test_coupon_code_unique_per_org_only():
    org, _ = make_org()
    other, _ = make_org("other")
    _coupon(org)
    _coupon(other)  # same code, different org: fine


def test_discount_shown_on_printed_invoice(client):
    org, owner = make_org()
    sub = _sub(org)
    _coupon(org)
    services.apply_coupon(sub, "save10", today=TODAY)
    from billing.services import create_invoice
    inv = create_invoice(sub)
    client.force_login(owner)
    url = reverse("billing:invoice_print", args=[inv.id])
    html = client.get(url).content.decode()
    assert "SAVE10" in html and "-10.00" in html


def test_apply_coupon_view_cross_tenant(client):
    org, owner = make_org()
    other, _ = make_org("other")
    other_sub = _sub(other)
    _coupon(org)
    client.force_login(owner)
    r = client.post(reverse("subscriptions:apply_coupon", args=[other_sub.id]), {"code": "save10"})
    assert r.status_code in (302, 403, 404) or b"Coupon applied" not in r.content
    other_sub.refresh_from_db()
    assert other_sub.coupon_id is None
