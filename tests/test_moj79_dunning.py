from datetime import timedelta

import pytest
from django.core import mail
from django.urls import reverse

from activity.models import ActivityLog
from billing.dunning import run_dunning
from billing.models import DunningSettings, Invoice, InvoiceReminder
from billing.services import create_invoice
from common.testing import active_status, make_subscription
from setting.forms import DunningSettingsForm

pytestmark = pytest.mark.django_db


def _invoice(org, email="c@example.com", lang=""):
    sub = make_subscription(org, status=active_status())
    sub.customer.email = email
    sub.customer.language = lang
    sub.customer.save()
    return create_invoice(sub)


def _cfg(org, **kw):
    kw.setdefault("schedule", "-3,1,7,14")
    return DunningSettings.objects.create(organization=org, **kw)


def test_schedule_math_and_idempotent(org_a):
    _cfg(org_a)
    inv = _invoice(org_a)
    d = inv.due_date
    assert run_dunning(d - timedelta(days=4))["reminders_sent"] == 0
    assert run_dunning(d - timedelta(days=3))["reminders_sent"] == 1
    assert run_dunning(d - timedelta(days=3))["reminders_sent"] == 0
    assert run_dunning(d)["reminders_sent"] == 0  # no stage between -3 and +1
    assert run_dunning(d + timedelta(days=1))["reminders_sent"] == 1
    assert run_dunning(d + timedelta(days=1))["reminders_sent"] == 0
    assert sorted(InvoiceReminder.objects.values_list("offset_days", flat=True)) == [-3, 1]
    assert ActivityLog.objects.filter(action="reminder_sent", org_id=org_a.id).count() == 2


def test_disabled_org_sends_nothing(org_a):
    _cfg(org_a, enabled=False)
    inv = _invoice(org_a)
    assert run_dunning(inv.due_date + timedelta(days=30))["reminders_sent"] == 0
    assert mail.outbox == []


def test_final_attempt_moves_subscription_past_due_once(org_a):
    _cfg(org_a, schedule="1,7", max_attempts=2)
    inv = _invoice(org_a)
    d = inv.due_date
    before = (inv.amount, inv.status, inv.due_date)
    run_dunning(d + timedelta(days=1))
    inv.subscription.refresh_from_db()
    assert inv.subscription.status.name == "active"
    r = run_dunning(d + timedelta(days=7))
    assert r["subscriptions_past_due"] == 1
    inv.subscription.refresh_from_db()
    assert inv.subscription.status.name == "past_due"
    assert run_dunning(d + timedelta(days=8))["subscriptions_past_due"] == 0
    log = ActivityLog.objects.get(action="status_changed", entity_type="subscription")
    assert log.org_id.int == org_a.id and log.user is None
    assert log.metadata["before"] == "active" and log.metadata["after"] == "past_due"
    inv.refresh_from_db()
    assert (inv.amount, inv.status, inv.due_date) == before
    assert Invoice.objects.filter(pk=inv.pk).exists()


def test_paid_and_credited_untouched(org_a):
    _cfg(org_a, schedule="1", max_attempts=1)
    for status in ("paid", "credited", "cancelled"):
        inv = _invoice(org_a)
        inv.status = status
        inv.save()
        run_dunning(inv.due_date + timedelta(days=5))
        inv.subscription.refresh_from_db()
        assert inv.subscription.status.name == "active"
    assert mail.outbox == [] and InvoiceReminder.objects.count() == 0


def test_isolation_per_org_policy(org_a, org_b):
    _cfg(org_a, enabled=False)
    ia = _invoice(org_a, "a@x.com")
    ib = _invoice(org_b, "b@x.com")
    run_dunning(ib.due_date + timedelta(days=30))
    assert [m.to for m in mail.outbox] == [["b@x.com"]]
    assert not InvoiceReminder.objects.filter(invoice=ia).exists()
    assert not DunningSettings.objects.filter(organization=org_b).exists()


def test_language_templates(org_a):
    _cfg(org_a, schedule="0")
    run_dunning(_invoice(org_a, "ar@x.com", "ar").due_date)
    run_dunning(_invoice(org_a, "en@x.com", "en").due_date)
    ar, en = mail.outbox
    assert "مستحقة اليوم" in ar.body and "due today" not in ar.body
    assert "due today" in en.body and "مستحقة" not in en.body


def test_settings_validation():
    ok = DunningSettingsForm({"enabled": "on", "schedule": "14, 1,-3,1", "max_attempts": 4})
    assert ok.is_valid() and ok.cleaned_data["schedule"] == "-3,1,14"
    for bad in ({"schedule": "abc", "max_attempts": 4}, {"schedule": "", "max_attempts": 4},
                {"schedule": "1,9999", "max_attempts": 4}, {"schedule": "1", "max_attempts": 0}):
        assert not DunningSettingsForm(bad).is_valid()


def test_settings_view_scoped_logged_and_permission(owner_client, org_a, org_b):
    r = owner_client.post(reverse("setting:dunning_settings"),
                          {"schedule": "2,9", "max_attempts": 2, "enabled": "on"}, HTTP_HX_REQUEST="true")
    assert r.status_code == 200
    row = DunningSettings.objects.get(organization=org_a)
    assert row.schedule == "2,9" and not DunningSettings.objects.filter(organization=org_b).exists()
    assert ActivityLog.objects.filter(org_id=org_a.id, metadata__setting="dunning").exists()
    bad = owner_client.post(reverse("setting:dunning_settings"), {"schedule": "x", "max_attempts": 2}, HTTP_HX_REQUEST="true")
    assert bad["HX-Retarget"] == "#dunning-form"
    row.refresh_from_db()
    assert row.schedule == "2,9"
    assert owner_client.get(reverse("setting:view_settings")).status_code == 200


def test_invoice_detail_shows_only_own_reminders(owner_client, org_a):
    _cfg(org_a, schedule="0")
    inv = _invoice(org_a)
    run_dunning(inv.due_date)
    r = owner_client.get(reverse("billing:invoice_detail", args=[inv.id]))
    assert b"reminder-history" in r.content and b"c@example.com" in r.content


def test_viewer_cannot_edit_dunning_settings(viewer_client, org_a):
    viewer_client.post(reverse("setting:dunning_settings"),
                       {"schedule": "2", "max_attempts": 1}, HTTP_HX_REQUEST="true")
    assert not DunningSettings.objects.filter(organization=org_a).exists()
