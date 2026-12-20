"""Read-only REST API v1. Every query is scoped to the API key's organization."""
import functools

from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse
from django.utils.dateparse import parse_date
from django.views.decorators.csrf import csrf_exempt

from billing.models import CreditNote, Invoice, Payment
from customers.models import Customer
from subscriptions.models import Subscription

from . import keys, serializers

DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 100


def _error(status, code, detail, **headers):
    response = JsonResponse({"error": {"code": code, "detail": detail}}, status=status)
    for k, v in headers.items():
        response[k.replace("_", "-")] = v
    return response


def _rate_limited(key):
    """Fixed-window counter per key. Returns seconds to wait, or 0 when allowed."""
    limit = getattr(settings, "API_RATE_LIMIT_PER_MINUTE", 120)
    import time
    window = int(time.time() // 60)
    cache_key = f"api-rate:{key.pk}:{window}"
    cache.add(cache_key, 0, timeout=90)
    try:
        count = cache.incr(cache_key)
    except ValueError:
        cache.set(cache_key, 1, timeout=90)
        count = 1
    return 0 if count <= limit else 60 - int(time.time() % 60)


def api_view(view):
    @csrf_exempt
    @functools.wraps(view)
    def wrapper(request, *args, **kwargs):
        header = request.headers.get("Authorization", "")
        raw = header[7:].strip() if header[:7].lower() == "bearer " else ""
        key = keys.authenticate(raw)
        if key is None:
            return _error(401, "unauthorized", "Missing, invalid or revoked API key",
                          WWW_Authenticate="Bearer")
        if request.method not in ("GET", "HEAD"):
            return _error(405, "method_not_allowed", "This API is read-only", Allow="GET, HEAD")
        if key.organization.status != "active":
            return _error(403, "organization_inactive", "Organization is not active")
        wait = _rate_limited(key)
        if wait:
            return _error(429, "rate_limited", "Too many requests", Retry_After=str(wait))
        request.api_key = key
        request.organization = key.organization
        return view(request, *args, **kwargs)
    return wrapper


def _int_param(request, name, default, lo, hi):
    try:
        value = int(request.GET.get(name, default))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, value))


def _paginate(request, qs, serialize):
    size = _int_param(request, "page_size", DEFAULT_PAGE_SIZE, 1, MAX_PAGE_SIZE)
    page = _int_param(request, "page", 1, 1, 10**9)
    count = qs.count()
    offset = (page - 1) * size
    items = [serialize(o) for o in qs[offset:offset + size]]

    def link(p):
        q = request.GET.copy()
        q["page"], q["page_size"] = p, size
        return request.build_absolute_uri(f"{request.path}?{q.urlencode()}")

    return JsonResponse({
        "count": count, "page": page, "page_size": size, "results": items,
        "next": link(page + 1) if offset + size < count else None,
        "previous": link(page - 1) if page > 1 else None,
    })


def _filter_int(qs, request, param, field):
    value = request.GET.get(param)
    if value is None or value == "":
        return qs
    try:
        return qs.filter(**{field: int(value)})
    except ValueError:
        return qs.none()


def _filter_dates(qs, request, field):
    for suffix, lookup in (("_from", "gte"), ("_to", "lte")):
        raw = request.GET.get(f"{field}{suffix}")
        if raw:
            parsed = parse_date(raw)
            qs = qs.filter(**{f"{field}__{lookup}": parsed}) if parsed else qs.none()
    return qs


@api_view
def customers(request):
    qs = Customer.objects.for_org(request.organization).order_by("-id")
    if request.GET.get("email"):
        qs = qs.filter(email__iexact=request.GET["email"])
    if request.GET.get("q"):
        qs = qs.filter(name__icontains=request.GET["q"])
    return _paginate(request, qs, serializers.customer)


@api_view
def subscriptions(request):
    qs = (Subscription.objects.for_org(request.organization)
          .select_related("plan", "status").order_by("-id"))
    qs = _filter_int(qs, request, "customer_id", "customer_id")
    qs = _filter_int(qs, request, "plan_id", "plan_id")
    if request.GET.get("status"):
        qs = qs.filter(status__name__iexact=request.GET["status"])
    return _paginate(request, qs, serializers.subscription)


@api_view
def invoices(request):
    qs = (Invoice.objects.for_org(request.organization)
          .select_related("subscription__plan").order_by("-id"))
    if request.GET.get("status"):
        qs = qs.filter(status=request.GET["status"])
    qs = _filter_int(qs, request, "customer_id", "subscription__customer_id")
    qs = _filter_int(qs, request, "subscription_id", "subscription_id")
    qs = _filter_dates(qs, request, "issue_date")
    qs = _filter_dates(qs, request, "due_date")
    return _paginate(request, qs, serializers.invoice)


@api_view
def credit_notes(request):
    qs = CreditNote.objects.for_org(request.organization).select_related("invoice").order_by("-id")
    qs = _filter_int(qs, request, "invoice_id", "invoice_id")
    return _paginate(request, qs, serializers.credit_note)


@api_view
def payments(request):
    qs = Payment.objects.for_org(request.organization).order_by("-id")
    qs = _filter_int(qs, request, "invoice_id", "invoice_id")
    return _paginate(request, qs, serializers.payment)
