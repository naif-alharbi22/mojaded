from datetime import timedelta
from decimal import Decimal

import pytest
from django.core import mail
from django.core.management import call_command
from django.urls import reverse

from activity.models import ActivityLog
from billing import payments
from billing.models import DunningRetry, DunningSettings, Payment, PaymentAttempt
from billing.retries import RetryError, retry_now, run_payment_retries, due_slot
from billing.services import create_invoice, record_payment
from common.testing import active_status, make_subscription

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def cfg(settings, monkeypatch):
    settings.MOYASAR_SECRET_KEY = "sk_test_x"
    settings.PAYMENTS_CURRENCY = "SAR"
    settings.SITE_URL = "https://app.example"
    calls = []

    def post(self, path, payload):
        calls.append(payload)
        return {"id": f"inv_{len(calls)}", "url": f"https://pay.example/inv_{len(calls)}"}
    monkeypatch.setattr(payments.MoyasarProvider, "_post", post)
    return calls


def _invoice(org, email="c@example.com"):
    sub = make_subscription(org, status=active_status())
    sub.customer.email = email
    sub.customer.save()
    return create_invoice(sub)


def _cfg(org, **kw):
    kw.setdefault("retry_schedule", "1,3,5,7")
    return DunningSettings.objects.create(organization=org, **kw)


def _sub_status(inv):
    inv.subscription.refresh_from_db()
    return inv.subscription.status.name


def test_schedule_computation(org_a):
    inv = _invoice(org_a)
    offs = [1, 3, 5, 7]
    d = inv.due_date
    assert due_slot(inv, d, offs) == 0
    assert due_slot(inv, d + timedelta(days=1), offs) == 1
    assert due_slot(inv, d + timedelta(days=4), offs) == 2
    assert due_slot(inv, d + timedelta(days=30), offs) == 4


def test_retry_idempotent_notifies_and_logs(org_a, cfg):
    _cfg(org_a)
    inv = _invoice(org_a)
    d = inv.due_date
    assert run_payment_retries(d)["retries"] == 0
    assert run_payment_retries(d + timedelta(days=1))["retries"] == 1
    assert run_payment_retries(d + timedelta(days=1))["retries"] == 0
    assert run_payment_retries(d + timedelta(days=2))["retries"] == 0  # same slot, no burst
    assert DunningRetry.objects.filter(invoice=inv).count() == 1
    assert PaymentAttempt.objects.filter(invoice=inv).count() == 1 and len(cfg) == 1
    assert len(mail.outbox) == 1 and "https://pay.example/inv_1" in mail.outbox[0].body
    log = ActivityLog.objects.get(action="retry_attempted")
    assert log.org_id.int == org_a.id and log.metadata["attempt_no"] == 1
    assert log.metadata["result"] == "started" and log.metadata["notified"] is True


def test_status_transitions_to_unpaid_and_invoice_untouched(org_a):
    _cfg(org_a, grace_days=2)
    inv = _invoice(org_a)
    snap = (inv.amount, inv.status, inv.due_date)
    d = inv.due_date
    r = run_payment_retries(d + timedelta(days=1))
    assert r["past_due"] == 1 and _sub_status(inv) == "past_due"
    run_payment_retries(d + timedelta(days=8))  # last retry day + 1 < grace
    assert _sub_status(inv) == "past_due"
    r = run_payment_retries(d + timedelta(days=9))
    assert r["unpaid"] == 1 and _sub_status(inv) == "unpaid"
    assert run_payment_retries(d + timedelta(days=10))["unpaid"] == 0
    inv.refresh_from_db()
    assert (inv.amount, inv.status, inv.due_date) == snap
    changes = ActivityLog.objects.filter(action="status_changed", entity_type="subscription")
    assert [(c.metadata["before"], c.metadata["after"]) for c in changes.order_by("created_at")] == [
        ("active", "past_due"), ("past_due", "unpaid")]
    assert all(c.org_id.int == org_a.id for c in changes)


def test_final_action_cancelled(org_a):
    _cfg(org_a, final_action="cancelled", grace_days=0)
    inv = _invoice(org_a)
    run_payment_retries(inv.due_date + timedelta(days=7))
    assert _sub_status(inv) == "cancelled"
    inv.refresh_from_db()
    assert inv.status != "cancelled"  # invoices only change via credit note


def test_success_restores_active_and_no_overpayment(org_a):
    _cfg(org_a)
    inv = _invoice(org_a)
    d = inv.due_date
    run_payment_retries(d + timedelta(days=1))
    assert _sub_status(inv) == "past_due"
    attempt = PaymentAttempt.objects.get(invoice=inv)
    assert attempt.amount == inv.balance
    record_payment(inv, attempt.amount, method="card")
    assert _sub_status(inv) == "active"
    inv.refresh_from_db()
    assert inv.status == "paid"
    from billing.services import PaymentError
    with pytest.raises(PaymentError):
        record_payment(inv, Decimal("1"), method="card")
    assert Payment.objects.filter(invoice=inv).count() == 1
    assert run_payment_retries(d + timedelta(days=20))["retries"] == 0


def test_partial_payment_retries_remaining_balance(org_a):
    _cfg(org_a)
    inv = _invoice(org_a)
    record_payment(inv, Decimal("4.00"), method="cash")
    run_payment_retries(inv.due_date + timedelta(days=1))
    a = PaymentAttempt.objects.get(invoice=inv)
    inv.refresh_from_db()
    assert a.amount == inv.balance < inv.amount


def test_disabled_and_other_org_isolated(org_a, org_b):
    _cfg(org_a, retry_enabled=False)
    ia, ib = _invoice(org_a), _invoice(org_b)
    day = max(ia.due_date, ib.due_date) + timedelta(days=1)
    run_payment_retries(day)
    assert not DunningRetry.objects.filter(invoice=ia).exists()
    assert DunningRetry.objects.filter(invoice=ib).exists()
    assert run_payment_retries(day, organization=org_a)["retries"] == 0
    assert not DunningRetry.objects.filter(organization=org_a).exists()
    assert DunningRetry.objects.get(invoice=ib).organization_id == org_b.id


def test_provider_failure_recorded_and_notified(org_a, monkeypatch):
    _cfg(org_a)
    inv = _invoice(org_a)

    def boom(self, path, payload):
        raise payments.PaymentsError("down")
    monkeypatch.setattr(payments.MoyasarProvider, "_post", boom)
    run_payment_retries(inv.due_date + timedelta(days=1))
    r = DunningRetry.objects.get(invoice=inv)
    assert r.outcome == "failed" and len(mail.outbox) == 1
    assert ActivityLog.objects.filter(action="retry_attempted", metadata__result="failed").exists()


def test_retry_now_guard_and_log(org_a, cfg):
    inv = _invoice(org_a)
    retry = retry_now(inv, org_a.owner_user)
    assert retry.kind == "manual" and len(cfg) == 1
    with pytest.raises(RetryError):
        retry_now(inv, org_a.owner_user)  # open attempt just created: no double charge
    log = ActivityLog.objects.get(action="retry_attempted")
    assert log.user_id == org_a.owner_user.id


def test_retry_now_paid_invoice_rejected(org_a):
    inv = _invoice(org_a)
    record_payment(inv, inv.balance, method="cash")
    with pytest.raises(RetryError):
        retry_now(inv, org_a.owner_user)


def test_retry_now_view_tenant_scoped(owner_client, org_a, org_b):
    mine, theirs = _invoice(org_a), _invoice(org_b)
    r = owner_client.post(reverse("billing:retry_payment", args=[mine.id]), HTTP_HX_REQUEST="true")
    assert r.status_code == 200 and DunningRetry.objects.filter(invoice=mine).count() == 1
    r = owner_client.post(reverse("billing:retry_payment", args=[theirs.id]), HTTP_HX_REQUEST="true")
    assert r.status_code == 404 and not DunningRetry.objects.filter(invoice=theirs).exists()
    assert owner_client.get(reverse("billing:retry_payment", args=[mine.id])).status_code == 405


def test_management_command(org_a, monkeypatch):
    inv = _invoice(org_a)  # no DunningSettings row => defaults
    later = inv.due_date + timedelta(days=400)
    monkeypatch.setattr("django.utils.timezone.localdate", lambda *a, **k: later)
    call_command("retry_failed_payments")
    call_command("retry_failed_payments")
    assert DunningRetry.objects.filter(invoice=inv).count() == 1
    assert _sub_status(inv) == "unpaid"


def test_settings_form_validation(owner_client, org_a):
    url = reverse("setting:dunning_settings")
    ok = owner_client.post(url, {"enabled": "on", "schedule": "1", "max_attempts": 2,
                                 "retry_enabled": "on", "retry_schedule": "2,4", "grace_days": 3,
                                 "final_action": "cancelled"}, HTTP_HX_REQUEST="true")
    assert ok.status_code == 200
    row = DunningSettings.objects.get(organization=org_a)
    assert (row.retry_schedule, row.grace_days, row.final_action) == ("2,4", 3, "cancelled")
    for bad in ({"retry_schedule": "0,3"}, {"retry_schedule": "x"}, {"final_action": "delete"},
                {"grace_days": 99}):
        data = {"schedule": "1", "max_attempts": 2, "retry_schedule": "2", "grace_days": 1,
                "final_action": "unpaid", **bad}
        owner_client.post(url, data, HTTP_HX_REQUEST="true")
    row.refresh_from_db()
    assert row.retry_schedule == "2,4"
