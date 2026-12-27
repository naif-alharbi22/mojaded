from datetime import date
from decimal import Decimal

import pytest
from django.core import mail
from django.test import Client
from django.urls import reverse

from activity.models import ActivityLog
from billing import portal
from billing.dunning import run_dunning
from billing.models import CreditNote, Invoice
from billing.services import create_invoice
from common.testing import active_status, make_org, make_subscription
from subscriptions import services
from subscriptions import usage
from subscriptions.models import MeteredItem

pytestmark = pytest.mark.django_db


def _sub(org, **kw):
    return make_subscription(org, status=active_status(), **kw)


def _paused_midperiod(org, owner=None):
    sub = _sub(org)
    inv = create_invoice(sub)
    sub.refresh_from_db()
    sub.next_billing_date = date(2026, 7, 1)
    sub.save()
    services.pause_subscription(sub, user=owner, today=date(2026, 6, 16))
    sub.refresh_from_db()
    return sub, inv


def test_pause_issues_credit_note_capped_and_logged():
    org, owner = make_org()
    sub, inv = _paused_midperiod(org, owner)
    note = CreditNote.objects.get(invoice=inv)
    assert note.amount <= inv.amount and sub.pause_credited == note.subtotal
    assert note.amount == inv.amount / 2 or abs(note.amount - inv.amount / 2) <= Decimal("0.02")
    assert Invoice.objects.get(pk=inv.pk).amount == inv.amount  # invoice untouched
    log = ActivityLog.objects.filter(entity_id=sub.id, action="status_changed").latest("created_at")
    assert log.user == owner and log.metadata["credit_note"] == note.display_number
    assert log.metadata["changed_fields"]["status"] == {"old": "active", "new": "paused"}


def test_no_double_credit_on_resume_and_gapless_numbers():
    org, _ = make_org()
    sub, inv = _paused_midperiod(org)
    _, new = services.resume_subscription(sub, today=date(2026, 8, 1))
    sub.refresh_from_db()
    assert sub.credit_balance == 0 and sub.pause_credited == 0
    assert new.subtotal == sub.amount and new.number == inv.number + 1
    assert CreditNote.objects.filter(invoice__subscription=sub).count() == 1


def test_pause_at_period_end_no_credit_note():
    org, _ = make_org()
    sub = _sub(org)
    create_invoice(sub)
    services.pause_subscription(sub, at_period_end=True)
    assert CreditNote.objects.count() == 0


def test_dunning_skips_paused(settings):
    org, _ = make_org()
    sub = _sub(org)
    sub.customer.email = "c@example.com"
    sub.customer.save()
    inv = create_invoice(sub)
    services.pause_subscription(sub, today=inv.due_date)
    run_dunning(date(2030, 1, 1))
    assert len(mail.outbox) == 0
    assert not inv.reminders.exists() if hasattr(inv, "reminders") else True


def test_usage_rejected_while_paused():
    org, _ = make_org()
    sub = _sub(org)
    item = MeteredItem.objects.create(organization=org, plan=sub.plan, name="API", unit_price=Decimal("1"))
    services.pause_subscription(sub)
    with pytest.raises(usage.UsageError):
        usage.record_usage(sub, item, 5, idempotency_key="k1")


def test_invalid_transitions():
    org, _ = make_org()
    sub = _sub(org)
    with pytest.raises(services.SubscriptionError):
        services.resume_subscription(sub)
    services.pause_subscription(sub)
    with pytest.raises(services.SubscriptionError):
        services.pause_subscription(sub)


def test_portal_pause_resume_own_and_isolation():
    org, _ = make_org("a")
    other, _ = make_org("b")
    sub = _sub(org)
    osub = _sub(other)
    token = portal.issue_link(sub.customer, None)
    c = Client()
    r = c.post(reverse("billing:portal_pause", args=[token, sub.id]), {"when": "now"})
    assert r.status_code == 302 and "pause=paused" in r["Location"]
    sub.refresh_from_db()
    assert sub.status.name == "paused"
    assert ActivityLog.objects.filter(entity_id=sub.id, action="status_changed").exists()
    # another tenant's subscription is not reachable with this token
    assert c.post(reverse("billing:portal_pause", args=[token, osub.id]), {"when": "now"}).status_code == 404
    osub.refresh_from_db()
    assert osub.status.name == "active"
    assert c.post(reverse("billing:portal_resume", args=[token, sub.id])).status_code == 302
    sub.refresh_from_db()
    assert sub.status.name == "active"
    assert c.get(reverse("billing:portal_home", args=[token])).status_code == 200
    assert c.get(reverse("billing:portal_pause", args=[token, sub.id])).status_code == 405
