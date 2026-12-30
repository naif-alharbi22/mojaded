"""API write operations. Thin wrappers over the same forms/services the web UI uses;
every successful write is activity-logged with the API key as actor."""
import datetime

from django.db import transaction
from django.http import JsonResponse
from django.utils.dateparse import parse_date

from activity.models import ActivityLog
from activity.services import ActivityLogService
from customers.forms import CustomerForm
from customers.models import Customer
from subscriptions import services as sub_services
from subscriptions.models import Plan, Subscription

from . import keys, serializers


def _error(status, code, detail, **extra):
    return JsonResponse({"error": {"code": code, "detail": detail, **extra}}, status=status)


def _log(request, action, entity_type, entity_id, before, after):
    ActivityLogService.log(
        org_id=request.organization.id, action=action, entity_type=entity_type,
        entity_id=entity_id, user=None,
        ip_address=request.META.get("REMOTE_ADDR") or None,
        metadata={"actor": keys.actor(request.api_key), "source": "api",
                  "before": before, "after": after},
    )


_NO_BODY = "Body must be a JSON object"


def create_customer(request, data):
    if data is None:
        return _error(400, "invalid_json", _NO_BODY)
    form = CustomerForm({k: v for k, v in data.items() if isinstance(v, (str, int))})
    if not form.is_valid():
        return _error(400, "validation_error", "Invalid customer",
                      fields={k: [str(e) for e in v] for k, v in form.errors.items()})
    with transaction.atomic():
        customer = form.save(commit=False)
        customer.organization = request.organization
        customer.save()
        body = serializers.customer(customer)
        _log(request, ActivityLog.Action.CREATED, ActivityLog.EntityType.CLIENT,
             customer.pk, None, body)
    return JsonResponse(body, status=201)


def create_subscription(request, data):
    if data is None:
        return _error(400, "invalid_json", _NO_BODY)
    org = request.organization
    try:
        customer_id, plan_id = int(data.get("customer_id")), int(data.get("plan_id"))
    except (TypeError, ValueError):
        return _error(400, "invalid_request", "customer_id and plan_id are required integers")
    start = datetime.date.today()
    if data.get("start_date"):
        start = parse_date(str(data["start_date"]))
        if start is None:
            return _error(400, "invalid_start_date", "start_date must be YYYY-MM-DD")
    customer = Customer.objects.for_org(org).filter(pk=customer_id).first()
    plan = Plan.objects.for_org(org).filter(pk=plan_id).first()
    if customer is None or plan is None:
        return _error(404, "not_found", "Customer or plan not found")
    if customer.anonymised_at:
        return _error(400, "invalid_request", "Customer has been anonymised")
    with transaction.atomic():
        sub = sub_services.create_subscription(
            organization=org, customer=customer, plan=plan, start_date=start)
        sub = Subscription.objects.select_related("plan", "status").get(pk=sub.pk)
        body = serializers.subscription(sub)
        _log(request, ActivityLog.Action.CREATED, ActivityLog.EntityType.SUBSCRIPTION,
             sub.pk, None, body)
    return JsonResponse(body, status=201)


def cancel_subscription(request, pk, data):
    if data is None:
        return _error(400, "invalid_json", _NO_BODY)
    sub = (Subscription.objects.for_org(request.organization)
           .select_related("plan", "status", "organization", "customer").filter(pk=pk).first())
    if sub is None:
        return _error(404, "not_found", "Not found")
    before = serializers.subscription(sub)
    reason = str(data.get("reason") or "")[:500]
    with transaction.atomic():
        try:
            sub_services.cancel_subscription(sub, reason=reason, at_period_end=True)
        except sub_services.SubscriptionError as exc:
            return _error(409, "invalid_state", str(exc))
        sub.refresh_from_db()
        after = serializers.subscription(sub)
        _log(request, ActivityLog.Action.CANCELLED, ActivityLog.EntityType.SUBSCRIPTION,
             sub.pk, before, after)
    return JsonResponse(after, status=200)
