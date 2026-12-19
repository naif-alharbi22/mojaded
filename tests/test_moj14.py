from datetime import date, timedelta

import pytest
from django.core import mail
from django.core.management import call_command

from billing.dunning import run_dunning
from billing.models import Invoice, InvoiceReminder
from billing.services import create_invoice
from common.testing import active_status, make_org, make_subscription

pytestmark = pytest.mark.django_db


def _invoice(org, email="c@example.com"):
    sub = make_subscription(org, status=active_status())
    if email:
        sub.customer.email = email
        sub.customer.save()
    inv = create_invoice(sub)
    return inv


def test_stages_before_on_after_and_idempotent(org_a):
    inv = _invoice(org_a)
    due = inv.due_date
    assert run_dunning(due - timedelta(days=10))["reminders_sent"] == 0
    assert run_dunning(due - timedelta(days=3))["reminders_sent"] == 1
    assert run_dunning(due - timedelta(days=3))["reminders_sent"] == 0
    assert run_dunning(due)["reminders_sent"] == 1
    assert run_dunning(due + timedelta(days=4))["reminders_sent"] == 1
    assert len(mail.outbox) == 3
    assert "مستحقة" in mail.outbox[1].body and "due today" in mail.outbox[1].body
    assert mail.outbox[0].to == ["c@example.com"]


def test_no_catchup_burst(org_a):
    inv = _invoice(org_a)
    assert run_dunning(inv.due_date + timedelta(days=30))["reminders_sent"] == 1
    assert InvoiceReminder.objects.get().offset_days == 7


def test_max_attempts(org_a, settings):
    settings.DUNNING_MAX_ATTEMPTS = 1
    inv = _invoice(org_a)
    run_dunning(inv.due_date)
    run_dunning(inv.due_date + timedelta(days=8))
    assert InvoiceReminder.objects.count() == 1


def test_skips_paid_and_no_email(org_a):
    inv = _invoice(org_a, email=None)
    assert run_dunning(inv.due_date)["reminders_sent"] == 0
    inv2 = _invoice(org_a)
    inv2.status = "paid"
    inv2.save()
    assert run_dunning(inv2.due_date)["reminders_sent"] == 0
    assert mail.outbox == []


def test_tenant_scoped(org_a, org_b):
    a = _invoice(org_a, "a@x.com")
    _invoice(org_b, "b@x.com")
    run_dunning(a.due_date, organization=org_a)
    assert [m.to for m in mail.outbox] == [["a@x.com"]]
    r = InvoiceReminder.objects.get()
    assert r.organization_id == org_a.id and r.invoice_id == a.id


def test_failed_send_retries(org_a, monkeypatch):
    inv = _invoice(org_a)
    def boom(*a, **k):
        raise OSError("smtp down")
    monkeypatch.setattr("billing.dunning.send_mail", boom)
    assert run_dunning(inv.due_date)["reminders_sent"] == 0
    assert InvoiceReminder.objects.count() == 0
    monkeypatch.undo()
    assert run_dunning(inv.due_date)["reminders_sent"] == 1


def test_command(org_a, capsys):
    _invoice(org_a)
    call_command("send_dunning")
    assert "Dunning completed" in capsys.readouterr().out


def test_activity_log_on_send_and_failure(org_a, monkeypatch):
    from activity.models import ActivityLog
    inv = _invoice(org_a)
    run_dunning(inv.due_date)
    log = ActivityLog.objects.get(action="reminder_sent")
    assert log.user is None and log.org_id.int == org_a.id and log.entity_id.int == inv.id
    assert log.metadata["offset_days"] == 0 and log.metadata["recipient"] == "c@example.com"

    inv2 = _invoice(org_a, "d@example.com")
    def boom(*a, **k):
        raise OSError("smtp down")
    monkeypatch.setattr("billing.dunning.send_mail", boom)
    run_dunning(inv2.due_date)
    fail = ActivityLog.objects.get(action="reminder_failed")
    assert fail.entity_id.int == inv2.id and fail.org_id.int == org_a.id
    assert "smtp down" in fail.metadata["error"]
    assert InvoiceReminder.objects.filter(invoice=inv2).count() == 0
