from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from dateutil.relativedelta import relativedelta
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from activity.models import ActivityLog
from activity.services import ActivityLogService
from subscriptions.models import Coupon, Subscription, SubscriptionStatus


def create_subscription(*, organization, customer, plan, start_date):

    
    subscription = Subscription.objects.create(
        organization=organization,
        customer=customer,
        plan=plan,
        start_date=start_date,
    )
    apply_plan_trial(subscription)
    return subscription


# ── Cancellation & plan change ────────────────────────────────────────────
CENT = Decimal("0.01")


class SubscriptionError(Exception):
    pass


def _status(name, organization):
    qs = SubscriptionStatus.objects.filter(name__iexact=name)
    return (
        qs.filter(organization_id=organization.id).first()
        or qs.filter(organization__isnull=True).first()
        or SubscriptionStatus.objects.create(name=name, organization=organization)
    )


def _is_cancelled(sub):
    return bool(sub.status and sub.status.name.lower() == "cancelled")


def _log(sub, user, action, **meta):
    return ActivityLogService.log(
        org_id=sub.organization_id, action=action,
        entity_type=ActivityLog.EntityType.SUBSCRIPTION, entity_id=sub.id,
        user=user, metadata={"client_name": sub.customer.name, **meta},
    )


@transaction.atomic
def cancel_subscription(sub, *, reason="", at_period_end=False, user=None):
    """Cancel now, or flag it so the renewal job ends it at the period end."""
    if _is_cancelled(sub):
        raise SubscriptionError("Subscription is already cancelled")
    sub.cancellation_reason = reason or ""
    if sub.pause_at_period_end or sub.resume_date:
        sub.pause_at_period_end = False
        sub.resume_date = None
        sub.save(update_fields=["pause_at_period_end", "resume_date"])
    if at_period_end:
        sub.cancel_at_period_end = True
        sub.save(update_fields=["cancel_at_period_end", "cancellation_reason", "updated_at"])
    else:
        sub.cancel_at_period_end = False
        sub.status = _status("cancelled", sub.organization)
        sub.cancelled_at = timezone.now()
        sub.save(update_fields=["cancel_at_period_end", "status", "cancelled_at",
                                "cancellation_reason", "updated_at"])
    _log(sub, user, ActivityLog.Action.CANCELLED, reason=sub.cancellation_reason,
         at_period_end=at_period_end, effective_date=str(
             sub.next_billing_date if at_period_end else timezone.localdate()))
    if not at_period_end:
        from api import webhooks
        webhooks.subscription_cancelled(sub)
    return sub


@transaction.atomic
def undo_scheduled_cancellation(sub, *, user=None):
    if not sub.cancel_at_period_end:
        raise SubscriptionError("No scheduled cancellation")
    sub.cancel_at_period_end = False
    sub.cancellation_reason = ""
    sub.save(update_fields=["cancel_at_period_end", "cancellation_reason", "updated_at"])
    _log(sub, user, ActivityLog.Action.UPDATED,
         changed_fields={"cancel_at_period_end": {"old": True, "new": False}})
    return sub


def finalize_scheduled_cancellation(sub):
    """Called by the renewal job when the period of a flagged subscription ends."""
    sub.cancel_at_period_end = False
    sub.status = _status("cancelled", sub.organization)
    sub.cancelled_at = timezone.now()
    sub.save(update_fields=["cancel_at_period_end", "status", "cancelled_at", "updated_at"])
    _log(sub, None, ActivityLog.Action.CANCELLED, reason=sub.cancellation_reason,
         at_period_end=True, effective_date=str(sub.next_billing_date))
    from api import webhooks
    webhooks.subscription_cancelled(sub)
    return sub


def _cycle_delta(cycle):
    return relativedelta(years=1) if cycle == "yearly" else relativedelta(months=1)


def _money(value):
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def compute_proration(*, old_amount, old_cycle, new_amount, new_cycle,
                      period_end, today):
    """Return (credit, charge, net) for the unused part of the current period.

    Remaining days are measured up to ``period_end`` (the next billing date);
    each plan is priced per day of its own cycle ending on ``period_end``.
    net > 0 is an extra charge, net < 0 a credit.
    """
    remaining = max((period_end - today).days, 0)

    def part(amount, cycle):
        total = (period_end - (period_end - _cycle_delta(cycle))).days
        return _money(Decimal(amount) * min(remaining, total) / total)

    credit = part(old_amount, old_cycle)
    charge = part(new_amount, new_cycle)
    return credit, charge, charge - credit


@transaction.atomic
def change_plan(sub, new_plan, *, user=None, today=None):
    """Switch plan mid-cycle; bill/credit the prorated difference."""
    from billing.models import Invoice
    from billing.services import apply_vat, record_issued

    today = today or timezone.localdate()
    if new_plan.organization_id != sub.organization_id:
        raise SubscriptionError("Plan belongs to another organization")
    if _is_cancelled(sub):
        raise SubscriptionError("Cannot change the plan of a cancelled subscription")
    if sub.plan_id == new_plan.id:
        raise SubscriptionError("Subscription is already on this plan")
    if not sub.next_billing_date:
        raise SubscriptionError("Subscription has no billing period")
    if is_paused(sub):
        raise SubscriptionError("Cannot change the plan of a paused subscription")

    old_plan = sub.plan
    old_amount = sub.amount
    old_cycle = old_plan.billing_cycle
    credit, charge, net = compute_proration(
        old_amount=old_amount, old_cycle=old_cycle, new_amount=new_plan.amount,
        new_cycle=new_plan.billing_cycle, period_end=sub.next_billing_date, today=today,
    )

    sub.plan = new_plan
    sub._schedule_snapshot = sub._schedule_values()  # keep next_billing_date as is
    invoice = None
    if net > 0:
        invoice = Invoice(
            organization=sub.organization, subscription=sub, invoice_type="adjustment",
            issue_date=today, due_date=today,
        )
        apply_vat(invoice, net)
        invoice.save()
        record_issued(invoice, user)
    elif net < 0:
        sub.credit_balance = (sub.credit_balance or Decimal("0")) + (-net)
    sub.save()

    _log(sub, user, ActivityLog.Action.UPDATED, changed_fields={
        "plan": {"old": old_plan.name, "new": new_plan.name},
        "amount": {"old": str(old_amount), "new": str(new_plan.amount)},
    }, proration={"credit": str(credit), "charge": str(charge), "net": str(net)})
    return invoice, net


# ── Pause & resume ────────────────────────────────────────────────────────
def is_paused(sub):
    return bool(sub.status and sub.status.name.lower() == "paused")


def _status_name(sub):
    return sub.status.name.lower() if sub.status_id else ""


def _log_status(sub, user, old, new, **meta):
    return _log(sub, user, ActivityLog.Action.STATUS_CHANGED,
                changed_fields={"status": {"old": old, "new": new}}, **meta)


@transaction.atomic
def pause_subscription(sub, *, at_period_end=False, resume_date=None, user=None,
                       today=None):
    """Pause billing now, or schedule the pause for the next billing date.

    While paused the renewal job creates no invoices. ``resume_date`` (optional)
    makes the renewal job resume the subscription automatically.
    """
    today = today or timezone.localdate()
    if _status_name(sub) != "active":
        raise SubscriptionError("Only an active subscription can be paused")
    if sub.cancel_at_period_end:
        raise SubscriptionError("Remove the scheduled cancellation before pausing")
    if sub.pause_at_period_end:
        raise SubscriptionError("A pause is already scheduled")
    effective = sub.next_billing_date if at_period_end else today
    if at_period_end and not effective:
        raise SubscriptionError("Subscription has no billing period")
    if resume_date and resume_date <= effective:
        raise SubscriptionError("Resume date must be after the pause date")
    sub.resume_date = resume_date
    if at_period_end:
        sub.pause_at_period_end = True
        sub.save(update_fields=["pause_at_period_end", "resume_date", "updated_at"])
        _log(sub, user, ActivityLog.Action.UPDATED, changed_fields={
            "pause_at_period_end": {"old": False, "new": True}},
            effective_date=str(effective),
            resume_date=str(resume_date) if resume_date else None)
        return sub
    _apply_pause(sub, user, effective)
    return sub


def _apply_pause(sub, user, effective):
    old = _status_name(sub)
    sub.status = _status("paused", sub.organization)
    sub.pause_at_period_end = False
    sub.paused_at = effective
    sub.save(update_fields=["status", "pause_at_period_end", "paused_at",
                            "resume_date", "updated_at"])
    _log_status(sub, user, old, "paused", paused_at=str(effective),
                resume_date=str(sub.resume_date) if sub.resume_date else None)


def finalize_scheduled_pause(sub):
    """Called by the renewal job when the period of a flagged subscription ends."""
    _apply_pause(sub, None, sub.next_billing_date)
    return sub


def paused_credit(sub):
    """Unused, already-billed part of the period that was interrupted by the pause."""
    if not sub.paused_at or not sub.next_billing_date or sub.paused_at >= sub.next_billing_date:
        return Decimal("0.00")
    cycle = sub.plan.billing_cycle
    credit, _, _ = compute_proration(
        old_amount=sub.amount, old_cycle=cycle, new_amount=0, new_cycle=cycle,
        period_end=sub.next_billing_date, today=sub.paused_at)
    return credit


@transaction.atomic
def resume_subscription(sub, *, user=None, today=None):
    """Resume now: a new period starts today and is invoiced immediately.

    The unused part of the period that was already billed when the pause began
    is credited against that invoice, so the paused interval is never billed
    twice. Invoice numbering stays gapless (create_invoice allocates it).
    Resuming an active subscription only clears a scheduled pause.
    """
    from billing.services import create_invoice

    today = today or timezone.localdate()
    if _status_name(sub) == "active" and sub.pause_at_period_end:
        sub.pause_at_period_end = False
        sub.resume_date = None
        sub.save(update_fields=["pause_at_period_end", "resume_date", "updated_at"])
        _log(sub, user, ActivityLog.Action.UPDATED, changed_fields={
            "pause_at_period_end": {"old": True, "new": False}})
        return sub, None
    if not is_paused(sub):
        raise SubscriptionError("Subscription is not paused")
    credit = paused_credit(sub)
    paused_at = sub.paused_at
    sub.status = _status("active", sub.organization)
    sub.next_billing_date = today
    sub._schedule_snapshot = sub._schedule_values()
    sub.paused_at = None
    sub.resume_date = None
    sub.credit_balance = (sub.credit_balance or Decimal("0")) + credit
    sub.save(update_fields=["status", "next_billing_date", "paused_at", "resume_date",
                            "credit_balance", "updated_at"])
    invoice = create_invoice(sub, user)
    _log_status(sub, user, "paused", "active", paused_at=str(paused_at),
                resumed_on=str(today), proration_credit=str(credit),
                invoice_id=invoice.pk)
    return sub, invoice


# ── Trials ────────────────────────────────────────────────────────────────
def apply_plan_trial(sub):
    """Start a trial when the plan has trial days: no invoice until trial_end."""
    days = sub.plan.trial_days
    if not days or sub.trial_end or _is_cancelled(sub):
        return sub
    sub.trial_end = sub.start_date + timedelta(days=days)
    sub.next_billing_date = sub.trial_end
    sub.status = _status("trialing", sub.organization)
    sub._schedule_snapshot = sub._schedule_values()
    sub.save(update_fields=["trial_end", "next_billing_date", "status", "updated_at"])
    return sub


def is_trialing(sub):
    return bool(sub.status and sub.status.name.lower() == "trialing")


@transaction.atomic
def convert_trial(sub):
    """End the trial: subscription becomes active and the first invoice is created."""
    from billing.services import create_invoice
    if not is_trialing(sub):
        raise SubscriptionError("Subscription is not in a trial")
    sub.status = _status("active", sub.organization)
    sub.save(update_fields=["status", "updated_at"])
    invoice = create_invoice(sub)
    _log(sub, None, ActivityLog.Action.UPDATED,
         changed_fields={"status": {"old": "trialing", "new": "active"}},
         trial_end=str(sub.trial_end))
    return invoice


# ── Coupons ───────────────────────────────────────────────────────────────
class CouponError(SubscriptionError):
    pass


def validate_coupon(organization, code, *, today=None):
    """Return a usable Coupon of ``organization`` or raise CouponError."""
    today = today or timezone.localdate()
    coupon = Coupon.objects.for_org(organization).filter(
        code=(code or "").strip().upper()).first()
    if coupon is None:
        raise CouponError("Invalid coupon code")
    if not coupon.is_active:
        raise CouponError("Coupon is not active")
    if coupon.valid_from and today < coupon.valid_from:
        raise CouponError("Coupon is not valid yet")
    if coupon.valid_until and today > coupon.valid_until:
        raise CouponError("Coupon has expired")
    if coupon.max_redemptions is not None and coupon.times_redeemed >= coupon.max_redemptions:
        raise CouponError("Coupon has reached its redemption limit")
    return coupon


@transaction.atomic
def apply_coupon(sub, code, *, user=None, today=None):
    """Attach a coupon to the subscription; its discount applies to each invoice."""
    coupon = validate_coupon(sub.organization, code, today=today)
    # Re-check under a row lock so concurrent redemptions cannot exceed the cap.
    coupon = Coupon.objects.select_for_update().get(pk=coupon.pk)
    coupon = validate_coupon(sub.organization, coupon.code, today=today)
    if sub.coupon_id == coupon.id:
        raise CouponError("Coupon already applied")
    if sub.coupon_id:
        raise CouponError("Subscription already has a coupon")
    Coupon.objects.filter(pk=coupon.pk).update(times_redeemed=F("times_redeemed") + 1)
    sub.coupon = coupon
    sub.save(update_fields=["coupon", "updated_at"])
    _log(sub, user, ActivityLog.Action.UPDATED, changed_fields={
        "coupon": {"old": None, "new": coupon.code}})
    return coupon
