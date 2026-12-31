from datetime import date

from django.shortcuts import render
from django.utils import timezone
from django.http import HttpResponse
from django.views.decorators.http import require_http_methods

from accounts.permissions import permission_denied_response, require_permission
from common.toast_utils import toast_response
from customers import privacy
from customers.models import Customer
from subscriptions.forms import CouponForm, NewSubscriptionForm, PlanForm
from subscriptions.models import Coupon, Plan, Subscription, SubscriptionStatus, UsageRecord
from activity.services import ActivityLogService
from django.db import transaction
from django.db.models import Count, Q
from django.utils.translation import gettext as _
from subscriptions import services
from billing.services import SellerDetailsError


def paywall(request):
    return HttpResponse(_("Your account is suspended. Contact the administrator."))


def account_inactive(request):
    return render(request, "account_inactive.html")


@require_permission("subscriptions.view")
def subscriptions(request):
    subs = Subscription.objects.for_org(request.organization).select_related("customer", "plan")

    search_query = request.GET.get("search", "")
    status_query = request.GET.get("status", "")

    if search_query:
        subs = subs.filter(customer__name__icontains=search_query)
    
    if status_query.isdigit():
        subs = subs.filter(status_id=int(status_query))

    context = {
        "subscriptions": subs.select_related("status"),
        "status_choices": SubscriptionStatus.objects.filter(
            Q(organization=request.organization) | Q(organization__isnull=True)
        ).order_by("-is_default", "name"),
        "search": search_query,
        "status": status_query,
        "can_privacy": privacy.can_manage_privacy(request.user),
    }

    if request.headers.get("HX-Request"):
        return render(request, "subscription/index.html#content", context)

    return render(request, "subscription/index.html", context)


@require_permission("plans.view")
def plans_view(request):
    plans = Plan.objects.for_org(request.organization)

    search_query = request.GET.get("search", "")
    billing_cycle = request.GET.get("billing_cycle", "")

    if search_query:
        plans = plans.filter(name__icontains=search_query)
        
    if billing_cycle:
        plans = plans.filter(billing_cycle=billing_cycle)

    context = {
        "plans": plans,
        "search": search_query,
        "billing_cycle": billing_cycle,
    }

    if request.headers.get("HX-Request"):
        return render(request, "plans/index.html#content", context)

    return render(request, "plans/index.html", context)


@require_permission("subscriptions.create")
def new_subscriptions(request):
    org = request.organization

    if request.method == "POST":
        form = NewSubscriptionForm(request.POST, organization=org)
        if form.is_valid():
            subscription = form.save(commit=False)
            subscription.organization = org
            subscription.save()
            services.apply_plan_trial(subscription)
            from api import webhooks
            webhooks.subscription_created(subscription)
            ActivityLogService.subscription_created(
                org_id=org.id,
                subscription=subscription,
                user=request.user,
                ip=request.META.get("REMOTE_ADDR"),
            )
            return toast_response(_("Subscription created successfully"), type="success")
    else:
        form = NewSubscriptionForm(organization=org, initial={
            "start_date": timezone.localdate(),
            "status": "active",
            "duration_months": 1,
        })

    context = {
        "form": form,
        "customers": Customer.objects.for_org(org),
        "plans": Plan.objects.for_org(org),
        "status_choices": SubscriptionStatus.objects.filter(
            Q(organization=org) | Q(organization__isnull=True)
        ).order_by("-is_default", "name"),
        "today": timezone.localdate(),
    }

    return render(request, "subscription/modal.html", context)


@require_permission("plans.create")
def new_plan(request):
    if request.method == "POST":
        form = PlanForm(request.POST)
        if form.is_valid():
            plan = form.save(commit=False)
            plan.organization = request.organization
            plan.save()
            return toast_response(_("Plan added successfully"), type="success")
    else:
        form = PlanForm()

    return render(request, "plans/modal.html", {"form": form})


@require_permission("plans.edit")
def edit_plan(request, plan_id):
    plan = Plan.objects.for_org(request.organization).filter(id=plan_id).first()
    if plan is None:
        return permission_denied_response(request, "plans.edit")

    if request.method == "POST":
        # Snapshot before binding: ModelForm validation mutates the instance.
        old = {"amount": str(plan.amount), "billing_cycle": plan.billing_cycle}
        form = PlanForm(request.POST, instance=plan)
        if form.is_valid():
            with transaction.atomic():
                form.save()
                new = {"amount": str(plan.amount), "billing_cycle": plan.billing_cycle}
                ActivityLogService.plan_pricing_changed(
                    request.organization.id, plan, request.user, old, new,
                    ip=request.META.get("REMOTE_ADDR"),
                )
            return toast_response(_("Plan updated successfully"), type="success")
    else:
        form = PlanForm(instance=plan)

    return render(request, "plans/modal.html", {"form": form, "plan": plan})


def _versions_modal(request, plan, error=None, success=None):
    versions = list(plan.price_versions.annotate(n=Count("subscriptions")).order_by("-version"))
    latest_id = versions[0].id if versions else None
    grandfathered = Subscription.objects.for_org(request.organization).filter(
        plan=plan).exclude(price_version_id=latest_id).select_related("customer", "price_version")
    return render(request, "plans/versions_modal.html", {
        "plan": plan, "versions": versions, "latest_id": latest_id,
        "grandfathered": grandfathered, "error": error, "success": success,
    })


@require_permission("plans.view")
def plan_versions(request, plan_id):
    plan = Plan.objects.for_org(request.organization).filter(id=plan_id).first()
    if plan is None:
        return permission_denied_response(request, "plans.view")
    return _versions_modal(request, plan)


@require_http_methods(["POST"])
@require_permission("subscriptions.edit")
def migrate_price(request, subscription_id):
    sub = Subscription.objects.for_org(request.organization).filter(id=subscription_id).first()
    if sub is None:
        return permission_denied_response(request, "subscriptions.edit")
    error = success = None
    try:
        migrated = services.migrate_subscription_price(
            sub, user=request.user, ip=request.META.get("REMOTE_ADDR"))
        success = _("%(customer)s will move to v%(version)s from %(date)s") % {
            "customer": migrated.customer.name,
            "version": migrated.price_version.version,
            "date": migrated.next_billing_date,
        }
    except services.SubscriptionError as exc:
        error = _(str(exc))
    return _versions_modal(request, sub.plan, error=error, success=success)


@require_permission("subscriptions.edit")
def edit_subscription(request, subscription_id):
    org = request.organization
    subscription = Subscription.objects.for_org(org).filter(id=subscription_id).first()
    if subscription is None:
        return permission_denied_response(request, "subscriptions.edit")

    if request.method == "POST":
        form = NewSubscriptionForm(request.POST, instance=subscription, organization=org)
        if form.is_valid():
            form.save()
            return toast_response(_("Subscription updated successfully"), type="success")
    else:
        form = NewSubscriptionForm(instance=subscription, organization=org)

    context = {
        "form": form,
        "customers": Customer.objects.for_org(org),
        "plans": Plan.objects.for_org(org),
        "subscription": subscription,
        "status_choices": SubscriptionStatus.objects.filter(
            Q(organization=org) | Q(organization__isnull=True)
        ).order_by("-is_default", "name"),
        "today": timezone.localdate(),
    }

    return render(request, "subscription/modal.html", context)


@require_http_methods(["DELETE"])
@require_permission("subscriptions.delete")
def delete_subscription(request, subscription_id):
    subscription = Subscription.objects.for_org(request.organization).filter(id=subscription_id).first()
    if subscription is None:
        return permission_denied_response(request, "subscriptions.delete")
    subscription.delete()
    return toast_response(_("Subscription deleted successfully"), type="success")


@require_http_methods(["DELETE"])
@require_permission("plans.delete")
def delete_plan(request, plan_id):
    plan = Plan.objects.for_org(request.organization).filter(id=plan_id).first()
    if plan is None:
        return permission_denied_response(request, "plans.delete")
    plan.delete()
    return toast_response(_("Plan deleted successfully"), type="success")


def _own_subscription(request, subscription_id, perm):
    return Subscription.objects.for_org(request.organization).filter(id=subscription_id).first()


@require_permission("subscriptions.edit")
def cancel_subscription_view(request, subscription_id):
    sub = _own_subscription(request, subscription_id, "subscriptions.edit")
    if sub is None:
        return permission_denied_response(request, "subscriptions.edit")
    if request.method == "POST":
        try:
            if request.POST.get("action") == "undo":
                services.undo_scheduled_cancellation(sub, user=request.user)
                return toast_response(_("Scheduled cancellation removed"), type="success")
            services.cancel_subscription(
                sub,
                reason=request.POST.get("reason", "").strip(),
                at_period_end=request.POST.get("when") == "period_end",
                user=request.user,
            )
        except services.SubscriptionError as exc:
            return toast_response(str(exc), type="error")
        return toast_response(_("Subscription cancelled"), type="success")
    return render(request, "subscription/cancel_modal.html", {"subscription": sub})


@require_permission("subscriptions.edit")
def pause_subscription_view(request, subscription_id):
    sub = _own_subscription(request, subscription_id, "subscriptions.edit")
    if sub is None:
        return permission_denied_response(request, "subscriptions.edit")
    if request.method == "POST":
        try:
            if request.POST.get("action") == "resume":
                _sub, invoice = services.resume_subscription(sub, user=request.user)
                return toast_response(_("Subscription resumed"), type="success")
            raw = request.POST.get("resume_date", "").strip()
            resume_date = None
            if raw:
                try:
                    resume_date = date.fromisoformat(raw)
                except ValueError:
                    return toast_response(_("Enter a valid date"), type="error")
            services.pause_subscription(
                sub, at_period_end=request.POST.get("when") == "period_end",
                resume_date=resume_date, user=request.user)
        except services.SubscriptionError as exc:
            return toast_response(str(exc), type="error")
        except SellerDetailsError as exc:
            return toast_response(str(exc), type="error")
        return toast_response(_("Subscription paused"), type="success")
    return render(request, "subscription/pause_modal.html", {"subscription": sub})


@require_permission("subscriptions.edit")
def change_plan_view(request, subscription_id):
    sub = _own_subscription(request, subscription_id, "subscriptions.edit")
    if sub is None:
        return permission_denied_response(request, "subscriptions.edit")
    plans = Plan.objects.for_org(request.organization)
    if request.method == "POST":
        plan = plans.filter(id=request.POST.get("plan") or 0).first()
        if plan is None:
            return toast_response(_("Select a valid plan"), type="error")
        try:
            _invoice, net = services.change_plan(sub, plan, user=request.user)
        except services.SubscriptionError as exc:
            return toast_response(str(exc), type="error")
        return toast_response(_("Plan changed"), type="success")
    return render(request, "subscription/change_plan_modal.html",
                  {"subscription": sub, "plans": plans})


@require_permission("subscriptions.edit")
def apply_coupon_view(request, subscription_id):
    sub = _own_subscription(request, subscription_id, "subscriptions.edit")
    if sub is None:
        return permission_denied_response(request, "subscriptions.edit")
    if request.method == "POST":
        try:
            if request.POST.get("remove"):
                services.remove_coupon(sub, user=request.user)
                return toast_response(_("Coupon removed"), type="success")
            services.apply_coupon(sub, request.POST.get("code", ""), user=request.user)
        except services.SubscriptionError as exc:
            return toast_response(_(str(exc)), type="error")
        return toast_response(_("Coupon applied"), type="success")
    return render(request, "subscription/coupon_modal.html", {"subscription": sub})


# ── Coupon management (per organization; never deleted, only deactivated) ──
@require_permission("coupons.view")
def coupons_view(request):
    coupons = Coupon.objects.for_org(request.organization).order_by("-is_active", "-created_at")
    q = request.GET.get("search", "").strip()
    if q:
        coupons = coupons.filter(code__icontains=q.upper())
    ctx = {"coupons": coupons, "search": q, "today": timezone.localdate()}
    if request.headers.get("HX-Request"):
        return render(request, "coupons/index.html#content", ctx)
    return render(request, "coupons/index.html", ctx)


@require_permission("coupons.create")
def new_coupon(request):
    form = CouponForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        try:
            services.create_coupon(
                request.organization, user=request.user, code=d["code"],
                discount_type=d["discount_type"], value=d["value"], duration=d["duration"],
                duration_cycles=d["duration_cycles"], max_redemptions=d["max_redemptions"],
                valid_from=d["valid_from"], valid_until=d["valid_until"])
        except services.CouponError as exc:
            form.add_error(None, _(str(exc)))
        else:
            return toast_response(_("Coupon created"), type="success")
    return render(request, "coupons/modal.html", {"form": form})


@require_http_methods(["POST"])
@require_permission("coupons.edit")
def deactivate_coupon_view(request, coupon_id):
    coupon = Coupon.objects.for_org(request.organization).filter(id=coupon_id).first()
    if coupon is None:
        return permission_denied_response(request, "coupons.edit")
    try:
        services.deactivate_coupon(coupon, user=request.user)
    except services.CouponError as exc:
        return toast_response(_(str(exc)), type="error")
    return toast_response(_("Coupon deactivated"), type="success")


# ── Metered (usage-based) billing ──
@require_permission("plans.edit")
def metered_items_view(request, plan_id):
    plan = Plan.objects.for_org(request.organization).filter(id=plan_id).first()
    if plan is None:
        return permission_denied_response(request, "plans.edit")
    if request.method == "POST":
        from subscriptions import usage
        from subscriptions.models import MeteredItem
        item = None
        if request.POST.get("item_id"):
            item = MeteredItem.objects.for_org(request.organization).filter(
                plan=plan, id=request.POST.get("item_id") or 0).first()
            if item is None:
                return toast_response(_("Metered item not found"), type="error")
        try:
            usage.save_metered_item(
                plan, item=item, name=request.POST.get("name"),
                unit_price=request.POST.get("unit_price"),
                included_units=request.POST.get("included_units") or 0,
                is_active=(request.POST.get("is_active", "on") == "on") if item is None
                else bool(request.POST.get("is_active")),
                user=request.user)
        except usage.UsageError as exc:
            return render(request, "plans/metered_modal.html", {
                "plan": plan, "error": _(str(exc)), "posted": request.POST,
                "items": plan.metered_items.order_by("id")})
        return toast_response(_("Metered item saved"), type="success")
    return render(request, "plans/metered_modal.html",
                  {"plan": plan, "items": plan.metered_items.order_by("id")})


@require_permission("subscriptions.edit")
def usage_view(request, subscription_id):
    import uuid
    from subscriptions import usage
    from subscriptions.models import MeteredItem
    sub = _own_subscription(request, subscription_id, "subscriptions.edit")
    if sub is None:
        return permission_denied_response(request, "subscriptions.edit")
    items = MeteredItem.objects.for_org(request.organization).filter(
        plan_id=sub.plan_id, is_active=True).order_by("name")
    error = None
    if request.method == "POST":
        item = items.filter(id=request.POST.get("item") or 0).first()
        try:
            if item is None:
                raise usage.UsageError("Select a valid metered item")
            usage.record_usage(
                sub, item, request.POST.get("quantity"),
                idempotency_key=request.POST.get("idempotency_key"), user=request.user)
        except usage.UsageError as exc:
            error = _(str(exc))
        else:
            return toast_response(_("Usage recorded"), type="success")
    records = (UsageRecord.objects.for_org(request.organization).filter(subscription=sub)
               .select_related("item").order_by("-id")[:20])
    return render(request, "subscription/usage_modal.html", {
        "subscription": sub, "items": items, "records": records, "error": error,
        "idempotency_key": uuid.uuid4().hex})
