"""Dunning: idempotent reminder emails before, on and after an invoice due date."""
import logging

from django.conf import settings
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.template.loader import render_to_string
from django.utils import timezone

from activity.models import ActivityLog
from activity.services import ActivityLogService
from billing.models import Invoice, InvoiceReminder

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


def pending_stage(invoice, today, schedule):
    """Latest schedule offset already reached; None if nothing is due yet."""
    days_from_due = (today - invoice.due_date).days
    reached = [o for o in schedule if o <= days_from_due]
    return reached[-1] if reached else None


def _send(invoice, recipient, offset):
    ctx = {
        "invoice": invoice,
        "organization": invoice.organization,
        "customer": invoice.subscription.customer,
        "offset": offset,
        "before": offset < 0,
        "on_due": offset == 0,
        "after": offset > 0,
        "days": abs(offset),
    }
    subject = render_to_string("emails/dunning_subject.txt", ctx).strip().replace("\n", " ")
    body = render_to_string("emails/dunning.txt", ctx)
    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [recipient])


def run_dunning(today=None, organization=None):
    """Send due reminders. Safe to run repeatedly: one email per (invoice, stage).

    Only the latest reached stage is sent per run (no catch-up bursts), and at
    most ``DUNNING_MAX_ATTEMPTS`` reminders are ever sent per invoice.
    Tenant-scoped: each invoice is emailed to its own organization's customer.
    """
    today = today or timezone.localdate()
    schedule = _schedule()
    max_attempts = getattr(settings, "DUNNING_MAX_ATTEMPTS", len(schedule))
    sent = skipped = 0
    invoices = Invoice.objects.filter(
        status__in=["pending", "overdue", "partially_paid"], subscription__isnull=False
    ).select_related("organization", "subscription__customer").order_by("id")
    if organization is not None:
        invoices = invoices.filter(organization=organization)
    for invoice in invoices:
        offset = pending_stage(invoice, today, schedule)
        email = invoice.subscription.customer.email
        if offset is None or not email:
            skipped += 1
            continue
        try:
            with transaction.atomic():
                done = InvoiceReminder.objects.filter(invoice=invoice)
                if done.count() >= max_attempts or done.filter(offset_days=offset).exists():
                    skipped += 1
                    continue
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
    return {"reminders_sent": sent, "skipped": skipped}
