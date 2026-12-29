from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from dateutil.relativedelta import relativedelta
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.translation import gettext_noop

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
    from api import webhooks
    webhooks.subscription_created(subscription)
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


def _log(sub, user, action, ip=None, **meta):
    return ActivityLogService.log(
        org_id=sub.organization_id, action=action,
        entity_type=ActivityLog.EntityType.SUBSCRIPTION, entity_id=sub.id,
        user=user, ip_address=ip, metadata={"client_name": sub.customer.name, **meta},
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
def change_plan(sub, new_plan, *, user=None, today=None, credit_as_note=False, ip=None,
                extra_log=None):
    """Switch plan mid-cycle; bill/credit the prorated difference.

    A proration credit goes to ``credit_balance`` unless ``credit_as_note`` is set and
    a prior invoice can absorb it, in which case a credit note is issued (prior
    invoices are never edited).
    """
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
            vat_treatment=sub.customer.vat_treatment,
            vat_exemption_reason=sub.customer.vat_exemption_reason,
            issue_date=today, due_date=today,
            service_start=today if sub.next_billing_date > today else None,
            service_end=(sub.next_billing_date - timedelta(days=1))
            if sub.next_billing_date > today else None,
        )
        apply_vat(invoice, net)
        invoice.save()
        record_issued(invoice, user)
    credit_note = None
    if net < 0:
        if credit_as_note:
            credit_note = _proration_credit_note(sub, -net, user)
        if credit_note is None:
            sub.credit_balance = (sub.credit_balance or Decimal("0")) + (-net)
    sub.pending_plan = None
    sub.save()

    meta = {"proration": {"credit": str(credit), "charge": str(charge), "net": str(net)}}
    if invoice is not None:
        meta["invoice"] = invoice.display_number
    if credit_note is not None:
        meta["credit_note"] = credit_note.display_number
    meta.update(extra_log or {})
    _log(sub, user, ActivityLog.Action.UPDATED, ip=ip, changed_fields={
        "plan": {"old": old_plan.name, "new": new_plan.name},
        "amount": {"old": str(old_amount), "new": str(new_plan.amount)},
    }, **meta)
    return invoice, net


def _proration_credit_note(sub, net_credit, user, reason=gettext_noop("Plan change proration credit")):
    """Credit note (gross, VAT included) on the latest invoice that can absorb it."""
    from billing.models import Invoice
    from billing.services import CreditNoteError, compute_vat, create_credit_note

    for inv in Invoice.objects.filter(
        organization_id=sub.organization_id, subscription=sub,
    ).exclude(status__in=("cancelled", "credited", "draft")).order_by("-issue_date", "-id"):
        _tax, gross = compute_vat(net_credit, inv.vat_rate)
        if inv.remaining_amount >= gross:
            try:
                return create_credit_note(
                    inv, reason=reason, amount=gross, user=user)
            except CreditNoteError:
                return None
    return None


# ── Plan change requested by the customer (portal) ────────────────────────
_PER_MONTH = {"monthly": Decimal("1"), "yearly": Decimal("12")}


def monthly_equivalent(plan):
    return Decimal(plan.amount) / _PER_MONTH.get(plan.billing_cycle, Decimal("1"))


def is_upgrade(old_plan, new_plan):
    return monthly_equivalent(new_plan) > monthly_equivalent(old_plan)


def preview_plan_change(sub, new_plan, *, today=None):
    """What the customer would be charged now: dict(kind, net, vat, total, effective)."""
    today = today or timezone.localdate()
    if not is_upgrade(sub.plan, new_plan):
        return {"kind": "downgrade", "net": Decimal("0.00"), "vat": Decimal("0.00"),
                "total": Decimal("0.00"), "effective": sub.next_billing_date}
    from billing.services import compute_vat
    _c, _ch, net = compute_proration(
        old_amount=sub.amount, old_cycle=sub.plan.billing_cycle, new_amount=new_plan.amount,
        new_cycle=new_plan.billing_cycle, period_end=sub.next_billing_date, today=today)
    rate = Decimal("0") if sub.customer.vat_treatment != "standard" else sub.organization.vat_rate
    tax, total = compute_vat(max(net, Decimal("0")), rate)
    return {"kind": "upgrade", "net": net, "vat": tax, "total": total, "effective": today}


def request_plan_change(sub, new_plan, *, ip=None, today=None):
    """Customer self-service: upgrade now (prorated), downgrade at period end.

    Every failure is audit-logged. Returns ``"upgraded"`` or ``"scheduled"``.
    """
    today = today or timezone.localdate()
    try:
        with transaction.atomic():
            sub = Subscription.objects.select_for_update(of=("self",)).select_related(
                "plan", "customer", "organization").get(pk=sub.pk, organization_id=sub.organization_id)
            if new_plan.organization_id != sub.organization_id:
                raise SubscriptionError("Plan belongs to another organization")
            if sub.plan_id == new_plan.id:
                if sub.pending_plan_id:
                    # Choosing the current plan cancels a scheduled downgrade.
                    old = sub.pending_plan
                    sub.pending_plan = None
                    sub.save(update_fields=["pending_plan", "updated_at"])
                    _log(sub, None, ActivityLog.Action.UPDATED, ip=ip, portal=True,
                         changed_fields={"pending_plan": {"old": old.name, "new": None}})
                    return "cleared"
                raise SubscriptionError("Subscription is already on this plan")
            if is_upgrade(sub.plan, new_plan):
                change_plan(sub, new_plan, today=today, credit_as_note=True, ip=ip,
                            extra_log={"portal": True, "kind": "upgrade"})
                return "upgraded"
            if _is_cancelled(sub) or is_paused(sub) or sub.cancel_at_period_end:
                raise SubscriptionError("This subscription cannot be changed")
            old = sub.pending_plan
            sub.pending_plan = new_plan
            sub.save(update_fields=["pending_plan", "updated_at"])
            _log(sub, None, ActivityLog.Action.UPDATED, ip=ip, portal=True, kind="downgrade",
                 changed_fields={"pending_plan": {"old": old.name if old else None, "new": new_plan.name}},
                 effective=str(sub.next_billing_date))
            return "scheduled"
    except SubscriptionError as exc:
        _log(sub, None, ActivityLog.Action.FAILED, ip=ip, portal=True, attempted="plan_change",
             error=str(exc), requested_plan=new_plan.name, requested_plan_id=new_plan.pk)
        raise


def apply_pending_plan(sub):
    """Renewal hook: switch to the scheduled downgrade plan before invoicing."""
    plan = sub.pending_plan
    if plan is None:
        return False
    old = sub.plan
    sub.pending_plan = None
    if plan.organization_id == sub.organization_id:
        sub.plan = plan
        sub._schedule_snapshot = sub._schedule_values()  # keep next_billing_date as is
    sub.save()
    _log(sub, None, ActivityLog.Action.UPDATED, changed_fields={
        "plan": {"old": old.name, "new": plan.name},
        "amount": {"old": str(old.amount), "new": str(plan.amount)},
    }, scheduled_downgrade=True)
    return True


# ── Pause & resume ────────────────────────────────────────────────────────
def is_paused(sub):
    return bool(sub.status and sub.status.name.lower() == "paused")


def _status_name(sub):
    return sub.status.name.lower() if sub.status_id else ""


def _log_status(sub, user, old, new, ip=None, **meta):
    return _log(sub, user, ActivityLog.Action.STATUS_CHANGED, ip=ip,
                changed_fields={"status": {"old": old, "new": new}}, **meta)


@transaction.atomic
def pause_subscription(sub, *, at_period_end=False, resume_date=None, user=None,
                       today=None, ip=None):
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
            effective_date=str(effective), ip=ip,
            resume_date=str(resume_date) if resume_date else None)
        return sub
    _apply_pause(sub, user, effective, ip=ip, credit_unused=True)
    return sub


def _apply_pause(sub, user, effective, ip=None, credit_unused=False):
    old = _status_name(sub)
    sub.status = _status("paused", sub.organization)
    sub.pause_at_period_end = False
    sub.paused_at = effective
    sub.pause_credited = Decimal("0.00")
    note = None
    if credit_unused:
        # Unused prepaid time: credit note on an invoice that can absorb it (invoices
        # are never edited). If none can, the credit is applied on resume instead.
        credit = paused_credit(sub)
        if credit > 0:
            note = _proration_credit_note(sub, credit, user, reason=gettext_noop(
                "Unused time credit for paused subscription"))
            if note is not None:
                sub.pause_credited = credit
    sub.save(update_fields=["status", "pause_at_period_end", "paused_at",
                            "pause_credited", "resume_date", "updated_at"])
    meta = {"credit_note": note.display_number} if note is not None else {}
    _log(sub, user, ActivityLog.Action.STATUS_CHANGED, ip=ip,
         changed_fields={"status": {"old": old, "new": "paused"}},
         paused_at=str(effective), pause_credit=str(sub.pause_credited),
         resume_date=str(sub.resume_date) if sub.resume_date else None, **meta)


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
def resume_subscription(sub, *, user=None, today=None, ip=None):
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
        _log(sub, user, ActivityLog.Action.UPDATED, ip=ip, changed_fields={
            "pause_at_period_end": {"old": True, "new": False}})
        return sub, None
    if not is_paused(sub):
        raise SubscriptionError("Subscription is not paused")
    # Part already credited by a credit note at pause time is not credited twice.
    credit = max(paused_credit(sub) - (sub.pause_credited or Decimal("0")), Decimal("0.00"))
    paused_at = sub.paused_at
    sub.status = _status("active", sub.organization)
    sub.next_billing_date = today
    sub._schedule_snapshot = sub._schedule_values()
    sub.paused_at = None
    sub.resume_date = None
    sub.pause_credited = Decimal("0.00")
    sub.credit_balance = (sub.credit_balance or Decimal("0")) + credit
    sub.save(update_fields=["status", "next_billing_date", "paused_at", "resume_date",
                            "pause_credited", "credit_balance", "updated_at"])
    invoice = create_invoice(sub, user)
    _log_status(sub, user, "paused", "active", ip=ip, paused_at=str(paused_at),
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


def _coupon_log(coupon, user, action, **meta):
    return ActivityLogService.log(
        org_id=coupon.organization_id, action=action,
        entity_type=ActivityLog.EntityType.COUPON, entity_id=coupon.pk,
        user=user, metadata={"code": coupon.code, **meta},
    )


def coupon_snapshot(coupon):
    return {
        "code": coupon.code, "discount_type": coupon.discount_type,
        "value": str(coupon.value), "duration": coupon.duration,
        "duration_cycles": coupon.duration_cycles,
        "max_redemptions": coupon.max_redemptions, "times_redeemed": coupon.times_redeemed,
        "valid_from": str(coupon.valid_from) if coupon.valid_from else None,
        "valid_until": str(coupon.valid_until) if coupon.valid_until else None,
        "is_active": coupon.is_active,
    }


@transaction.atomic
def create_coupon(organization, *, code, discount_type, value, duration="once",
                  duration_cycles=None, max_redemptions=None, valid_from=None,
                  valid_until=None, user=None):
    code = (code or "").strip().upper()
    if not code:
        raise CouponError(gettext_noop("Coupon code is required"))
    if len(code) > 50:
        raise CouponError(gettext_noop("Coupon code is too long"))
    if discount_type not in (Coupon.PERCENT, Coupon.FIXED):
        raise CouponError(gettext_noop("Invalid discount type"))
    try:
        value = Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)
    except Exception:
        raise CouponError(gettext_noop("Invalid discount value"))
    if not value.is_finite() or value <= 0:
        raise CouponError(gettext_noop("Discount value must be greater than zero"))
    if discount_type == Coupon.PERCENT and value > 100:
        raise CouponError(gettext_noop("A percentage discount cannot exceed 100"))
    if value >= Decimal("100000000"):
        raise CouponError(gettext_noop("Invalid discount value"))
    if duration not in (Coupon.ONCE, Coupon.REPEATING, Coupon.FOREVER):
        raise CouponError(gettext_noop("Invalid coupon duration"))
    if duration == Coupon.REPEATING:
        if not duration_cycles or int(duration_cycles) < 1:
            raise CouponError(gettext_noop("Repeating coupons need a number of billing cycles"))
        duration_cycles = int(duration_cycles)
    else:
        duration_cycles = None
    if max_redemptions is not None and int(max_redemptions) < 1:
        raise CouponError(gettext_noop("Maximum redemptions must be at least 1"))
    if valid_from and valid_until and valid_until < valid_from:
        raise CouponError(gettext_noop("The end date cannot be before the start date"))
    if Coupon.objects.for_org(organization).filter(code=code).exists():
        raise CouponError(gettext_noop("A coupon with this code already exists"))
    coupon = Coupon.objects.create(
        organization=organization, code=code, discount_type=discount_type, value=value,
        duration=duration, duration_cycles=duration_cycles,
        max_redemptions=max_redemptions, valid_from=valid_from, valid_until=valid_until,
    )
    _coupon_log(coupon, user, ActivityLog.Action.CREATED, after=coupon_snapshot(coupon))
    return coupon


@transaction.atomic
def deactivate_coupon(coupon, *, user=None):
    """Coupons are never deleted. Deactivating blocks new applications; subscriptions that
    already hold the coupon keep their remaining discounted cycles."""
    coupon = Coupon.objects.select_for_update().get(pk=coupon.pk)
    if not coupon.is_active:
        raise CouponError(gettext_noop("Coupon is already inactive"))
    before = coupon_snapshot(coupon)
    coupon.is_active = False
    coupon.save(update_fields=["is_active"])
    _coupon_log(coupon, user, ActivityLog.Action.DEACTIVATED,
                before=before, after=coupon_snapshot(coupon))
    return coupon


def validate_coupon(organization, code, *, today=None):
    """Return a usable Coupon of ``organization`` or raise CouponError."""
    today = today or timezone.localdate()
    coupon = Coupon.objects.for_org(organization).filter(
        code=(code or "").strip().upper()).first()
    if coupon is None:
        raise CouponError(gettext_noop("Invalid coupon code"))
    if not coupon.is_active:
        raise CouponError(gettext_noop("Coupon is not active"))
    if coupon.valid_from and today < coupon.valid_from:
        raise CouponError(gettext_noop("Coupon is not valid yet"))
    if coupon.valid_until and today > coupon.valid_until:
        raise CouponError(gettext_noop("Coupon has expired"))
    if coupon.max_redemptions is not None and coupon.times_redeemed >= coupon.max_redemptions:
        raise CouponError(gettext_noop("Coupon has reached its redemption limit"))
    return coupon


@transaction.atomic
def apply_coupon(sub, code, *, user=None, today=None):
    """Attach a coupon to the subscription; its discount applies to the next invoices."""
    Subscription.objects.select_for_update().get(pk=sub.pk)  # lock the row
    sub.refresh_from_db(fields=["coupon", "coupon_cycles_used"])
    coupon = validate_coupon(sub.organization, code, today=today)
    # Re-check under a row lock so concurrent redemptions cannot exceed the cap.
    coupon = Coupon.objects.select_for_update().get(pk=coupon.pk)
    coupon = validate_coupon(sub.organization, coupon.code, today=today)
    if sub.coupon_id == coupon.id:
        raise CouponError(gettext_noop("Coupon already applied"))
    if sub.coupon_id:
        raise CouponError(gettext_noop("Subscription already has a coupon"))
    before = coupon_snapshot(coupon)
    Coupon.objects.filter(pk=coupon.pk).update(times_redeemed=F("times_redeemed") + 1)
    sub.coupon = coupon
    sub.coupon_cycles_used = 0
    sub.save(update_fields=["coupon", "coupon_cycles_used", "updated_at"])
    coupon.refresh_from_db()
    _log(sub, user, ActivityLog.Action.UPDATED, changed_fields={
        "coupon": {"old": None, "new": coupon.code}})
    _coupon_log(coupon, user, ActivityLog.Action.APPLIED, subscription_id=sub.pk,
                client_name=sub.customer.name, before=before, after=coupon_snapshot(coupon))
    return coupon


@transaction.atomic
def remove_coupon(sub, *, user=None, reason="removed"):
    """Detach the coupon (future invoices are no longer discounted; issued ones stay)."""
    Subscription.objects.select_for_update().get(pk=sub.pk)  # lock the row
    sub.refresh_from_db(fields=["coupon", "coupon_cycles_used"])
    coupon = sub.coupon
    if coupon is None:
        raise CouponError(gettext_noop("Subscription has no coupon"))
    sub.coupon = None
    sub.coupon_cycles_used = 0
    sub.save(update_fields=["coupon", "coupon_cycles_used", "updated_at"])
    _log(sub, user, ActivityLog.Action.UPDATED, changed_fields={
        "coupon": {"old": coupon.code, "new": None}})
    _coupon_log(coupon, user, ActivityLog.Action.REMOVED, subscription_id=sub.pk,
                client_name=sub.customer.name, reason=reason)
    return coupon


def redeem_coupon_discount(sub, subtotal, *, user=None):
    """Called while issuing an invoice. Returns ``(discount, coupon_code)`` and consumes one
    discounted cycle; detaches the coupon once its duration is used up."""
    coupon = sub.coupon
    if coupon is None or not coupon.covers_cycle(sub.coupon_cycles_used):
        return Decimal("0.00"), ""
    discount = coupon.discount_for(subtotal)
    if discount <= 0:
        return Decimal("0.00"), ""
    sub.coupon_cycles_used += 1
    _coupon_log(coupon, user, ActivityLog.Action.REDEEMED, subscription_id=sub.pk,
                client_name=sub.customer.name, discount=str(discount),
                cycle=sub.coupon_cycles_used)
    if not coupon.covers_cycle(sub.coupon_cycles_used):
        sub.coupon = None
        sub.coupon_cycles_used = 0
        _coupon_log(coupon, user, ActivityLog.Action.REMOVED, subscription_id=sub.pk,
                    client_name=sub.customer.name, reason="duration_ended")
    sub.save(update_fields=["coupon", "coupon_cycles_used", "updated_at"])
    return discount, coupon.code


# ── Plan price versions ───────────────────────────────────────────────────
def subscriptions_on_old_price(plan):
    """Subscriptions of ``plan`` still pinned to a non-current version."""
    latest = plan.current_price
    return Subscription.objects.filter(
        organization_id=plan.organization_id, plan=plan,
    ).exclude(price_version=latest)


@transaction.atomic
def migrate_subscription_price(sub, *, user=None, ip=None):
    """Opt-in: move a grandfathered subscription to the plan's current price.

    Issued invoices are untouched; the new price applies from the next renewal
    invoice (VAT and rounding are computed there as for any invoice).
    """
    sub = Subscription.objects.select_for_update(of=("self",)).select_related(
        "plan", "customer", "price_version").get(pk=sub.pk, organization_id=sub.organization_id)
    if _is_cancelled(sub):
        raise SubscriptionError("Cannot migrate a cancelled subscription")
    latest = sub.plan.current_price
    if sub.price_version_id == latest.id:
        raise SubscriptionError("Subscription is already on the current price")
    old = sub.price_version
    old_amount = old.amount if old else sub.plan.amount
    sub.price_version = latest
    sub.save(update_fields=["price_version", "updated_at"])
    _log(sub, user, ActivityLog.Action.UPDATED, ip=ip, price_migration=True,
         effective=str(sub.next_billing_date), changed_fields={
             "price_version": {"old": old.version if old else None, "new": latest.version},
             "amount": {"old": str(old_amount), "new": str(latest.amount)},
         })
    return sub
