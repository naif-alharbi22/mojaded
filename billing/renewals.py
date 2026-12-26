from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from billing.models import Invoice
from billing.services import SellerDetailsError, change_invoice_status, create_invoice
from subscriptions.models import Subscription, SubscriptionStatus
from subscriptions.services import (
    SubscriptionError, convert_trial, finalize_scheduled_cancellation,
    apply_pending_plan, finalize_scheduled_pause, resume_subscription,
)

GRACE_DAYS = 7
PAST_DUE = "past_due"


def _past_due_status():
    return SubscriptionStatus.objects.get_or_create(
        name=PAST_DUE, organization=None
    )[0]


def run_renewals(today=None, grace_days=GRACE_DAYS):
    """Idempotent renewal pass across all organizations.

    1. Create a pending invoice for every active subscription whose billing
       date has arrived and that has no invoice (any status, incl. credited/cancelled) for that date.
    2. Mark pending invoices overdue once past the grace period and move the
       subscription to ``past_due``.
    Returns a dict of counts.
    """
    today = today or timezone.localdate()
    created = overdue = cancelled = 0

    due = (
        Subscription.objects.filter(
            status__name__iexact="active", next_billing_date__lte=today
        )
        .select_related("organization")
        .order_by("id")
    )
    trials = (
        Subscription.objects.filter(
            status__name__iexact="trialing", trial_end__lte=today
        ).order_by("id")
    )
    converted = 0
    for sub in trials:
        with transaction.atomic():
            sub = Subscription.objects.select_for_update().get(pk=sub.pk)
            if sub.status and sub.status.name.lower() == "trialing":
                if sub.cancel_at_period_end:
                    finalize_scheduled_cancellation(sub)
                    cancelled += 1
                else:
                    convert_trial(sub)
                    created += 1
                    converted += 1

    resumed = 0
    to_resume = Subscription.objects.filter(
        status__name__iexact="paused", resume_date__lte=today).order_by("id")
    for sub in to_resume:
        try:
            with transaction.atomic():
                sub = Subscription.objects.select_for_update().get(pk=sub.pk)
                if sub.status and sub.status.name.lower() == "paused":
                    resume_subscription(sub, today=today)
                    resumed += 1
                    created += 1
        except SellerDetailsError as exc:
            from billing.views import log_seller_blocked
            log_seller_blocked(sub.organization, None, str(exc))  # retried next run
        except SubscriptionError:
            continue

    for sub in due:
        with transaction.atomic():
            sub = Subscription.objects.select_for_update().get(pk=sub.pk)
            if sub.status.name.lower() != "active":
                continue  # changed (e.g. paused/resumed) since the query ran
            if sub.pause_at_period_end:
                finalize_scheduled_pause(sub)
                continue
            if sub.cancel_at_period_end:
                finalize_scheduled_cancellation(sub)
                cancelled += 1
                continue
            apply_pending_plan(sub)
            exists = Invoice.objects.filter(
                subscription=sub, due_date=sub.next_billing_date,
                invoice_type="subscription",
            ).exists()
            if not exists:
                try:
                    create_invoice(sub)
                except SellerDetailsError as exc:
                    from billing.views import log_seller_blocked
                    log_seller_blocked(sub.organization, None, str(exc))
                    continue  # seller details missing: skip, retried once they are filled in
                created += 1

    cutoff = today - timedelta(days=grace_days)
    late = Invoice.objects.filter(
        status="pending", due_date__lt=cutoff, subscription__isnull=False
    ).select_related("subscription")
    past_due = None
    for invoice in late:
        with transaction.atomic():
            change_invoice_status(invoice, "overdue")
            past_due = past_due or _past_due_status()
            sub = invoice.subscription
            if (sub.status.name.lower() if sub.status else "") == "active":
                sub.status = past_due
                sub.save(update_fields=["status", "updated_at"])
            overdue += 1

    return {"invoices_created": created, "invoices_overdue": overdue,
            "subscriptions_cancelled": cancelled,
            "trials_converted": converted, "subscriptions_resumed": resumed}
