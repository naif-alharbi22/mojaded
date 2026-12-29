"""Dunning: idempotent reminder emails around an invoice due date.

Per-organization settings (``DunningSettings``) drive the schedule; organizations
without a row fall back to the ``DUNNING_*`` Django settings. After the final
reminder the subscription moves to ``past_due``. Invoices are never modified.
"""
import logging

from django.conf import settings
from django.db import IntegrityError, transaction
from django.template.loader import render_to_string
from django.utils import timezone

from activity.models import ActivityLog
from activity.services import ActivityLogService
from billing import emailing
from billing.models import DunningSettings, Invoice, InvoiceReminder

logger = logging.getLogger(__name__)


def _log(invoice, action, offset, recipient, **extra):
    """System-actor activity entry (user=None) for a reminder event."""
    ActivityLogService.log(
        org_id=invoice.organization_id,
        action=action,
        entity_type=ActivityLog.EntityType.INVOICE,
        entity_id=invoice.id,
        metadata={
            "invoice_number": getattr(invoice, "number", None),
            "offset_days": offset,
            "recipient": recipient,
            "at": timezone.now().isoformat(),
            **extra,
        },
    )


def _schedule():
    return sorted(set(getattr(settings, "DUNNING_SCHEDULE", [-3, 0, 3, 7])))


def org_policy(organization, cache=None):
    """(enabled, schedule, max_attempts) for an organization."""
    if cache is not None and organization.pk in cache:
        return cache[organization.pk]
    row = DunningSettings.objects.filter(organization=organization).first()
    if row is None:
        schedule = _schedule()
        policy = (True, schedule, getattr(settings, "DUNNING_MAX_ATTEMPTS", len(schedule)))
    else:
        try:
            schedule = row.offsets()
        except ValueError:
            schedule = _schedule()
        policy = (row.enabled, schedule, row.max_attempts)
    if cache is not None:
        cache[organization.pk] = policy
    return policy


def pending_stage(invoice, today, schedule):
    """Latest schedule offset already reached; None if nothing is due yet."""
    days_from_due = (today - invoice.due_date).days
    reached = [o for o in schedule if o <= days_from_due]
    return reached[-1] if reached else None


def _send(invoice, recipient, offset):
    customer = invoice.subscription.customer
    lang = customer.language if customer.language in ("ar", "en") else ""
    ctx = {
        "invoice": invoice,
        "organization": invoice.organization,
        "customer": customer,
        "offset": offset,
        "before": offset < 0,
        "on_due": offset == 0,
        "after": offset > 0,
        "days": abs(offset),
        "lang": lang,
    }
    custom = emailing.render_custom(invoice.organization, "renewal_reminder", lang, {
        "customer_name": customer.name, "invoice_number": invoice.display_number,
        "amount": invoice.amount, "due_date": invoice.due_date.strftime("%Y-%m-%d"),
        "days": abs(offset), "timing": emailing.timing_phrase(lang, offset)})
    if custom:
        emailing.deliver(invoice.organization, custom[0], custom[1], [recipient], custom[2])
        return
    subject = render_to_string("emails/dunning_subject.txt", ctx).strip().replace("\n", " ")
    body = render_to_string("emails/dunning.txt", ctx)
    emailing.deliver(invoice.organization, subject, body, [recipient])


def _escalate(invoice, today):
    """After the final attempt: active subscription -> past_due (idempotent, logged)."""
    from billing.renewals import _past_due_status
    with transaction.atomic():
        sub = type(invoice.subscription).objects.select_for_update().get(pk=invoice.subscription_id)
        if not sub.status or sub.status.name.lower() != "active":
            return False
        before = sub.status.name
        sub.status = _past_due_status()
        sub.save(update_fields=["status", "updated_at"])
        ActivityLogService.log(
            org_id=invoice.organization_id, action=ActivityLog.Action.STATUS_CHANGED,
            entity_type=ActivityLog.EntityType.SUBSCRIPTION, entity_id=sub.pk,
            metadata={"before": before, "after": sub.status.name, "reason": "dunning_exhausted",
                      "invoice_number": invoice.display_number, "at": timezone.now().isoformat()},
        )
        return True


def run_dunning(today=None, organization=None):
    """Send due reminders. Safe to run repeatedly: one email per (invoice, stage).

    Only the latest reached stage is sent per run (no catch-up bursts), and at
    most ``max_attempts`` reminders are ever sent per invoice. Tenant-scoped:
    each invoice is emailed to its own organization's customer.
    """
    today = today or timezone.localdate()
    sent = skipped = escalated = 0
    cache = {}
    invoices = Invoice.objects.filter(
        status__in=["pending", "overdue", "partially_paid"], subscription__isnull=False
    ).select_related("organization", "subscription__customer", "subscription__status").order_by("id")
    if organization is not None:
        invoices = invoices.filter(organization=organization)
    for invoice in invoices:
        if invoice.subscription.status_id and invoice.subscription.status.name.lower() == "paused":
            skipped += 1  # no dunning while the subscription is paused
            continue
        enabled, schedule, max_attempts = org_policy(invoice.organization, cache)
        if not enabled:
            skipped += 1
            continue
        offset = pending_stage(invoice, today, schedule)
        email = invoice.subscription.customer.email
        if offset is None or not email:
            skipped += 1
            continue
        if invoice.balance <= 0:  # settled via payments/credit notes, status not yet synced
            skipped += 1
            continue
        try:
            with transaction.atomic():
                done = InvoiceReminder.objects.filter(invoice=invoice)
                if done.count() >= max_attempts or done.filter(offset_days=offset).exists():
                    skipped += 1
                else:
                    # The unique row is written first: a concurrent run loses here
                    # and never sends. If sending fails the row rolls back (retry).
                    InvoiceReminder.objects.create(
                        organization=invoice.organization, invoice=invoice,
                        offset_days=offset, recipient=email,
                    )
                    _send(invoice, email, offset)
                    _log(invoice, ActivityLog.Action.REMINDER_SENT, offset, email)
                    sent += 1
        except IntegrityError:
            skipped += 1
        except Exception as exc:  # SMTP failure: keep going with other invoices
            logger.exception("Dunning reminder failed for invoice %s", invoice.pk)
            skipped += 1
            # Logged outside the atomic block: the reminder row rolled back.
            _log(invoice, ActivityLog.Action.REMINDER_FAILED, offset, email,
                 error=str(exc)[:500])
            continue
        # Final attempt exhausted (all stages reached/sent) and the invoice is past due.
        sent_rows = InvoiceReminder.objects.filter(invoice=invoice)
        exhausted = (sent_rows.count() >= min(max_attempts, len(schedule))
                     or sent_rows.filter(offset_days=schedule[-1]).exists())
        if today > invoice.due_date and exhausted and _escalate(invoice, today):
            escalated += 1
    return {"reminders_sent": sent, "skipped": skipped, "subscriptions_past_due": escalated}
