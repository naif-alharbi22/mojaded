from datetime import date, timedelta

import pytest
from django.urls import reverse

from billing import portal
from billing.models import PaymentAttempt, PaymentMethod
from billing.payment_health import payment_health
from billing.services import create_invoice
from common.testing import active_status, make_subscription

pytestmark = pytest.mark.django_db
TODAY = date(2026, 6, 10)  # card 06/2026 ends 06-30 = 20 days


def _setup(org, exp=(6, 2026), card=True):
    sub = make_subscription(org, status=active_status())
    c = sub.customer
    if card:
        PaymentMethod.objects.create(
            organization=org, customer=c, provider="moyasar", token="tok_SECRET", brand="visa",
            last4="4242", exp_month=exp[0], exp_year=exp[1], is_default=True)
    return sub, c


def _fail(sub, status="failed"):
    inv = create_invoice(sub)
    return PaymentAttempt.objects.create(
        organization=inv.organization, invoice=inv, provider="moyasar", amount=inv.balance,
        currency="SAR", status=status), inv


def test_thresholds(org_a):
    _, c = _setup(org_a)
    h = payment_health(c, TODAY)
    assert (h["level"], h["reason"], h["days_left"]) == ("warning", "expiring", 20)
    assert payment_health(c, date(2026, 6, 23))["level"] == "danger"  # 7 days
    assert payment_health(c, date(2026, 6, 24))["level"] == "danger"
    assert payment_health(c, date(2026, 5, 31))["level"] == "warning"  # 30 days
    assert payment_health(c, date(2026, 5, 30)) is None  # 31 days
    assert payment_health(c, date(2026, 7, 1))["reason"] == "expired"


def test_no_card_no_failure_is_clear(org_a):
    _, c = _setup(org_a, card=False)
    assert payment_health(c, TODAY) is None


def test_failed_payment_danger_and_new_failure_changes_key(org_a):
    sub, c = _setup(org_a, exp=(12, 2030))
    assert payment_health(c, TODAY) is None
    a1, _ = _fail(sub)
    h1 = payment_health(c, TODAY)
    assert (h1["level"], h1["reason"]) == ("danger", "failed")
    a2, _ = _fail(sub)
    assert payment_health(c, TODAY)["key"] != h1["key"]  # dismissal returns on next failure


def test_success_after_failure_clears(org_a):
    sub, c = _setup(org_a, exp=(12, 2030))
    a, inv = _fail(sub)
    PaymentAttempt.objects.create(organization=org_a, invoice=inv, provider="moyasar",
                                  amount=inv.balance, currency="SAR", status="initiated")
    assert payment_health(c, TODAY) is None


def test_paid_invoice_failure_ignored(org_a):
    sub, c = _setup(org_a, exp=(12, 2030))
    _, inv = _fail(sub)
    inv.status = "paid"
    inv.save(update_fields=["status"])
    assert payment_health(c, TODAY) is None


def test_cross_tenant(org_a, org_b):
    sub_a, ca = _setup(org_a, exp=(12, 2030))
    _setup(org_b)
    _fail(sub_a)
    sub_b, cb = _setup(org_b, exp=(12, 2030))
    assert payment_health(cb, TODAY) is None
    assert payment_health(ca, TODAY)["reason"] == "failed"


def _page(client, c, lang="en"):
    t = portal.issue_link(c, None)
    return client.get(reverse("billing:portal_home", args=[t]), HTTP_ACCEPT_LANGUAGE=lang).content.decode()


def test_portal_banner_roles_and_absence(client, org_a, monkeypatch):
    import billing.views as v
    sub, c = _setup(org_a, exp=(12, 2030))
    assert 'id="payment-health"' not in _page(client, c)
    _fail(sub)
    html = _page(client, c)
    assert 'role="alert"' in html and 'href="#payment-method"' in html and 'id="payment-method"' in html
    assert "Your last payment failed" in html and "tok_SECRET" not in html


def test_portal_warning_role_status(client, org_a, monkeypatch):
    import billing.views as v
    sub, c = _setup(org_a)
    monkeypatch.setattr(v, "payment_health", lambda cust: payment_health(cust, TODAY))
    html = _page(client, c)
    assert 'ph-warning' in html and 'role="status"' in html and "expires in 20 days" in html


def test_portal_banner_arabic(client, org_a, monkeypatch):
    import billing.views as v
    sub, c = _setup(org_a)
    monkeypatch.setattr(v, "payment_health", lambda cust: payment_health(cust, TODAY))
    html = _page(client, c, "ar")
    assert "تحديث طريقة الدفع" in html and "تنتهي صلاحية بطاقتك" in html and "20" in html
