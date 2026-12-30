"""Read-only REST API v1. Every query is scoped to the API key's organization."""
import base64
import functools
import hashlib
import json
import time

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.utils.dateparse import parse_date
from django.views.decorators.csrf import csrf_exempt

from accounts.throttle import client_ip
from billing.models import CreditNote, Invoice, Payment
from customers.models import Customer
from subscriptions.models import MeteredItem, Subscription, UsageRecord
from subscriptions import usage as usage_service

from . import keys, serializers, writes
from .models import IdempotencyRecord

DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 100


def _error(status, code, detail, **headers):
    response = JsonResponse({"error": {"code": code, "detail": detail}}, status=status)
    for k, v in headers.items():
        response[k.replace("_", "-")] = v
    return response


def _rate_state(key):
    """Fixed-window counter per key. Returns (allowed, limit, remaining, reset_seconds)."""
    limit = getattr(settings, "API_RATE_LIMIT_PER_MINUTE", 120)
    now = time.time()
    window = int(now // 60)
    cache_key = f"api-rate:{key.pk}:{window}"
    cache.add(cache_key, 0, timeout=90)
    try:
        count = cache.incr(cache_key)
    except ValueError:
        cache.set(cache_key, 1, timeout=90)
        count = 1
    reset = max(1, 60 - int(now % 60))
    return count <= limit, limit, max(0, limit - count), reset


def _rate_headers(response, state):
    _, limit, remaining, reset = state
    response["X-RateLimit-Limit"] = str(limit)
    response["X-RateLimit-Remaining"] = str(remaining)
    response["X-RateLimit-Reset"] = str(reset)
    return response


def api_view(view=None, *, write=False):
    """Authenticated, rate-limited endpoint. ``write=True`` additionally allows POST."""
    if view is None:
        return lambda v: api_view(v, write=write)
    allowed = ("GET", "HEAD", "POST") if write else ("GET", "HEAD")

    @csrf_exempt
    @functools.wraps(view)
    def wrapper(request, *args, **kwargs):
        header = request.headers.get("Authorization", "")
        raw = header[7:].strip() if header[:7].lower() == "bearer " else ""
        key = keys.authenticate(raw, ip=client_ip(request))
        if key is None:
            return _error(401, "unauthorized", "Missing, invalid or revoked API key",
                          WWW_Authenticate="Bearer")
        if key.organization.status != "active":
            return _error(403, "organization_inactive", "Organization is not active")
        state = _rate_state(key)
        if not state[0]:
            keys.log_rate_limited(key, request.method, request.path, state[1],
                                  ip=client_ip(request))
            return _rate_headers(
                _error(429, "rate_limited", "Too many requests", Retry_After=str(state[3])), state)
        if request.method not in allowed:
            detail = ("This endpoint only accepts " + ", ".join(allowed)) if write \
                else "This API is read-only"
            return _rate_headers(_error(405, "method_not_allowed", detail,
                                        Allow=", ".join(allowed)), state)
        if request.method == "POST" and not key.can_write:
            return _rate_headers(
                _error(403, "insufficient_scope", "This API key is read-only"), state)
        request.api_key = key
        request.organization = key.organization
        return _rate_headers(view(request, *args, **kwargs), state)
    return wrapper


def _body_json(request):
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def idempotent(view):
    """Honour ``Idempotency-Key`` on a write endpoint: same key + same request replays
    the stored response; the same key with a different request is a 409. Only
    successful (2xx) responses are stored, so a failed attempt can be corrected."""
    @functools.wraps(view)
    def wrapper(request, *args, **kwargs):
        idem = (request.headers.get("Idempotency-Key") or "").strip()
        if request.method != "POST" or not idem:
            return view(request, *args, **kwargs)
        if len(idem) > 255:
            return _error(400, "invalid_idempotency_key", "Idempotency-Key is too long (max 255)")
        data = _body_json(request)
        canonical = json.dumps(data, sort_keys=True) if data is not None else request.body.decode("utf-8", "replace")
        digest = hashlib.sha256(f"{request.path}\n{canonical}".encode()).hexdigest()
        org = request.organization

        def replay():
            rec = IdempotencyRecord.objects.for_org(org).filter(key=idem).first()
            if rec is None:
                return None
            if rec.request_hash != digest:
                return _error(409, "idempotency_conflict",
                              "This Idempotency-Key was already used with a different request")
            response = JsonResponse(rec.response_body, status=rec.status_code)
            response["Idempotency-Replayed"] = "true"
            return response

        existing = replay()
        if existing is not None:
            return existing
        try:
            with transaction.atomic():
                response = view(request, *args, **kwargs)
                if 200 <= response.status_code < 300:
                    IdempotencyRecord.objects.create(
                        organization=org, api_key=request.api_key, key=idem, request_hash=digest,
                        status_code=response.status_code,
                        response_body=json.loads(response.content))
        except IntegrityError:  # a concurrent request with the same key won the race
            return replay() or _error(409, "idempotency_conflict", "Request already in progress")
        return response
    return wrapper


def _int_param(request, name, default, lo, hi):
    try:
        value = int(request.GET.get(name, default))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, value))


def _encode_cursor(pk):
    return base64.urlsafe_b64encode(str(pk).encode()).decode().rstrip("=")


def _decode_cursor(raw):
    try:
        return int(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode())
    except (ValueError, TypeError, UnicodeDecodeError):
        return None


def _paginate(request, qs, serialize, descending=True):
    """Keyset (cursor) pagination on the primary key: stable under inserts and
    O(page) regardless of depth. ``qs`` must be ordered by pk in ``descending``."""
    size = _int_param(request, "page_size", DEFAULT_PAGE_SIZE, 1, MAX_PAGE_SIZE)
    count = qs.count()
    raw = request.GET.get("cursor")
    if raw:
        last = _decode_cursor(raw)
        if last is None:
            return _error(400, "invalid_cursor", "The cursor is not valid")
        qs = qs.filter(pk__lt=last) if descending else qs.filter(pk__gt=last)
    rows = list(qs[:size + 1])
    has_more = len(rows) > size
    rows = rows[:size]
    next_cursor = _encode_cursor(rows[-1].pk) if has_more else None
    q = request.GET.copy()
    q.pop("cursor", None)
    q["page_size"] = size
    next_url = None
    if next_cursor:
        q["cursor"] = next_cursor
        next_url = request.build_absolute_uri(f"{request.path}?{q.urlencode()}")
    return JsonResponse({
        "count": count, "page_size": size, "results": [serialize(o) for o in rows],
        "next_cursor": next_cursor, "next": next_url,
    })


def _detail(model, request, pk, serialize, **select):
    obj = model.objects.for_org(request.organization).filter(pk=pk)
    if select.get("select_related"):
        obj = obj.select_related(*select["select_related"])
    obj = obj.first()
    if obj is None:
        return _error(404, "not_found", "Not found")
    return JsonResponse(serialize(obj))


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


@api_view(write=True)
@idempotent
def customers(request):
    if request.method == "POST":
        return writes.create_customer(request, _body_json(request))
    qs = Customer.objects.for_org(request.organization).order_by("-id")
    if request.GET.get("email"):
        qs = qs.filter(email__iexact=request.GET["email"])
    if request.GET.get("q"):
        qs = qs.filter(name__icontains=request.GET["q"])
    return _paginate(request, qs, serializers.customer)


@api_view
def customer_detail(request, pk):
    return _detail(Customer, request, pk, serializers.customer)


@api_view
def subscription_detail(request, pk):
    return _detail(Subscription, request, pk, serializers.subscription,
                   select_related=("plan", "status"))


@api_view
def invoice_detail(request, pk):
    return _detail(Invoice, request, pk, serializers.invoice,
                   select_related=("subscription__plan",))


@api_view
def credit_note_detail(request, pk):
    return _detail(CreditNote, request, pk, serializers.credit_note, select_related=("invoice",))


@api_view
def payment_detail(request, pk):
    return _detail(Payment, request, pk, serializers.payment)


@api_view(write=True)
@idempotent
def subscriptions(request):
    if request.method == "POST":
        return writes.create_subscription(request, _body_json(request))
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


@api_view
def metered_items(request):
    qs = (MeteredItem.objects.for_org(request.organization)
          .select_related("plan").order_by("id"))
    qs = _filter_int(qs, request, "plan_id", "plan_id")
    return _paginate(request, qs, serializers.metered_item, descending=False)


@api_view(write=True)
def usage(request):
    """GET lists usage records; POST ingests one, idempotent per ``idempotency_key``
    (JSON field or ``Idempotency-Key`` header). 201 = created, 200 = replay."""
    org = request.organization
    if request.method != "POST":
        qs = (UsageRecord.objects.for_org(org).select_related("item").order_by("-id"))
        qs = _filter_int(qs, request, "subscription_id", "subscription_id")
        qs = _filter_int(qs, request, "item_id", "item_id")
        if request.GET.get("billed") in ("true", "false"):
            qs = qs.filter(invoice__isnull=request.GET["billed"] == "false")
        return _paginate(request, qs, serializers.usage_record)
    data = _body_json(request)
    if data is None:
        return _error(400, "invalid_json", "Body must be a JSON object")
    key = request.headers.get("Idempotency-Key") or data.get("idempotency_key") or ""
    occurred_at = None
    if data.get("occurred_at"):
        from django.utils.dateparse import parse_datetime
        occurred_at = parse_datetime(str(data["occurred_at"]))
        if occurred_at is None:
            return _error(400, "invalid_occurred_at", "occurred_at must be an ISO 8601 datetime")
    try:
        sub_id, item_id = int(data.get("subscription_id")), int(data.get("item_id"))
    except (TypeError, ValueError):
        return _error(400, "invalid_request", "subscription_id and item_id are required integers")
    sub = (Subscription.objects.for_org(org).select_related("organization", "customer", "plan")
           .filter(pk=sub_id).first())
    item = MeteredItem.objects.for_org(org).filter(pk=item_id).first()
    if sub is None or item is None:
        return _error(404, "not_found", "Subscription or metered item not found")
    try:
        rec, created = usage_service.record_usage(
            sub, item, data.get("quantity"), idempotency_key=key, occurred_at=occurred_at,
            source="api")
    except usage_service.IdempotencyConflict as exc:
        return _error(409, "idempotency_conflict", str(exc))
    except usage_service.UsageError as exc:
        return _error(400, "invalid_request", str(exc))
    body = serializers.usage_record(rec)
    body["replayed"] = not created
    return JsonResponse(body, status=201 if created else 200)


@api_view(write=True)
@idempotent
def subscription_cancel(request, pk):
    """POST: cancel at the end of the current period (never immediately)."""
    if request.method != "POST":
        return _error(405, "method_not_allowed", "This endpoint only accepts POST", Allow="POST")
    return writes.cancel_subscription(request, pk, _body_json(request))
