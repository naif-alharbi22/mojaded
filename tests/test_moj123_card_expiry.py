from datetime import date

import pytest
from django.core import mail
from django.core.management import call_command

from activity.models import ActivityLog
from billing.card_expiry import run_card_expiry_reminders
from billing.models import CardExpiryReminder, PaymentMethod, PortalAccess
from common.testing import active_status, make_subscription
from subscriptions.models import SubscriptionStatus

pytestmark = pytest.mark.django_db
TODAY = date(2026, 6, 10)  # card exp 06/2026 -> ends 2026-06-30 = 20 days


@pytest.fixture(autouse=True)
def cfg(settings):
    settings.SITE_URL = "https://app.example"


def _card(org, exp=(6, 2026), status=None, email="c@example.com"):
    sub = make_subscription(org, status=status or active_status())
    c = sub.customer
    c.email = email
    c.save()
    m = PaymentMethod.objects.create(
        organization=org, customer=c, provider="moyasar", token="tok_SECRET", brand="visa",
        last4="4242", exp_month=exp[0], exp_year=exp[1], is_default=True)
    return m


def test_threshold_30_then_7_no_duplicates(org_a):
    _card(org_a)
    assert run_card_expiry_reminders(TODAY)["sent"] == 1
    assert run_card_expiry_reminders(TODAY)["sent"] == 0
    assert run_card_expiry_reminders(date(2026, 6, 25))["sent"] == 1  # 5 days -> 7 threshold
    assert run_card_expiry_reminders(date(2026, 6, 26))["sent"] == 0
    assert sorted(CardExpiryReminder.objects.values_list("threshold_days", flat=True)) == [7, 30]
    assert len(mail.outbox) == 2


def test_far_and_expired_cards_skipped(org_a):
    _card(org_a, exp=(12, 2026))
    _card(org_a, exp=(5, 2026))
    assert run_card_expiry_reminders(TODAY)["sent"] == 0


def test_closer_threshold_only_once_when_first_seen_late(org_a):
    _card(org_a)
    assert run_card_expiry_reminders(date(2026, 6, 28))["sent"] == 1
    assert CardExpiryReminder.objects.get().threshold_days == 7


def test_skips_paused_and_cancelled(org_a):
    _card(org_a, status=SubscriptionStatus.objects.get_or_create(name="paused")[0])
    _card(org_a, status=SubscriptionStatus.objects.get_or_create(name="cancelled")[0])
    assert run_card_expiry_reminders(TODAY)["sent"] == 0


def test_removed_card_skipped(org_a):
    m = _card(org_a)
    m.is_default = False
    m.save()
    assert run_card_expiry_reminders(TODAY)["sent"] == 0


def test_tenant_isolation(org_a, org_b):
    _card(org_a)
    _card(org_b, email="b@example.com")
    assert run_card_expiry_reminders(TODAY, organization=org_a)["sent"] == 1
    assert CardExpiryReminder.objects.get().organization_id == org_a.pk
    assert mail.outbox[0].to == ["c@example.com"]
    link = [ln for ln in mail.outbox[0].body.splitlines() if ln.startswith("https://app.example/")][0]
    assert "/portal/" in link and PortalAccess.objects.get().organization_id == org_a.pk


def test_logging_and_no_card_data(org_a):
    m = _card(org_a)
    run_card_expiry_reminders(TODAY)
    log = ActivityLog.objects.get(action="reminder_sent")
    assert log.org_id.int == org_a.pk and log.metadata["kind"] == "card_expiry"
    assert "tok_SECRET" not in str(log.metadata) and "tok_SECRET" not in mail.outbox[0].body
    assert m.last4 in mail.outbox[0].body


def test_failure_logged_and_retried(org_a, monkeypatch):
    _card(org_a)

    def boom(*a, **k):
        raise OSError("smtp down")
    monkeypatch.setattr("billing.card_expiry.send_mail", boom)
    assert run_card_expiry_reminders(TODAY)["failed"] == 1
    assert ActivityLog.objects.filter(action="reminder_failed").count() == 1
    assert not CardExpiryReminder.objects.exists()
    monkeypatch.undo()
    assert run_card_expiry_reminders(TODAY)["sent"] == 1


def test_revoked_portal_not_reenabled(org_a):
    m = _card(org_a)
    from django.utils import timezone
    PortalAccess.objects.create(customer=m.customer, organization=org_a, revoked_at=timezone.now())
    r = run_card_expiry_reminders(TODAY)
    assert r["failed"] == 1 and not mail.outbox


def test_command_runs(org_a):
    call_command("send_card_expiry_reminders")
