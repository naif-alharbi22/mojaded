"""Organization-admin UI for API keys and webhooks (settings.edit required)."""
import hmac
import os

from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from accounts.permissions import is_admin_level, require_admin_level, require_permission

from . import keys, webhooks
from .models import WEBHOOK_EVENTS, ApiKey, WebhookDelivery, WebhookEndpoint


def _context(request, **extra):
    org = request.user.organization
    can_webhooks = is_admin_level(request.user)
    ctx = {
        "can_manage_webhooks": can_webhooks,
        "api_keys": ApiKey.objects.for_org(org),
        "endpoints": WebhookEndpoint.objects.for_org(org) if can_webhooks else [],
        "deliveries": (WebhookDelivery.objects.for_org(org).select_related("endpoint")[:50]
                       if can_webhooks else []),
        "events": WEBHOOK_EVENTS,
    }
    ctx.update(extra)
    return ctx


@require_permission("settings.edit")
def api_settings(request):
    return render(request, "api/settings.html", _context(request))


@require_permission("settings.edit")
def api_docs(request):
    from .openapi import build_schema
    endpoints = []
    for path, ops in build_schema()["paths"].items():
        for method, op in ops.items():
            endpoints.append({"method": method.upper(), "path": path,
                              "scope": op["x-scope"], "summary": op["summary"]})
    return render(request, "api/docs.html", {"endpoints": endpoints,
                                             "operation_count": len(endpoints)})


@require_permission("settings.edit")
@require_POST
def key_create(request):
    try:
        key, raw = keys.create_key(request.user.organization, request.POST.get("name"), request.user,
                                  scope=request.POST.get("scope") or ApiKey.SCOPE_READ)
    except ValueError as exc:
        return render(request, "api/settings.html", _context(request, error=_(str(exc))))
    return render(request, "api/settings.html", _context(request, new_key=raw, new_key_obj=key))


@require_permission("settings.edit")
@require_POST
def key_revoke(request, key_id):
    key = get_object_or_404(ApiKey.objects.for_org(request.user.organization), pk=key_id)
    keys.revoke_key(key, request.user)
    return redirect("api_settings")


@require_admin_level
@require_POST
def endpoint_create(request):
    try:
        endpoint = webhooks.create_endpoint(
            request.user.organization, request.POST.get("url"),
            request.POST.getlist("events"), request.user)
    except webhooks.WebhookConfigError as exc:
        return render(request, "api/settings.html", _context(request, error=_(str(exc))))
    return render(request, "api/settings.html", _context(request, new_secret=endpoint.secret,
                                                         new_endpoint=endpoint))


@require_admin_level
@require_POST
def endpoint_disable(request, endpoint_id):
    endpoint = get_object_or_404(
        WebhookEndpoint.objects.for_org(request.user.organization), pk=endpoint_id)
    webhooks.disable_endpoint(endpoint, request.user)
    return redirect("api_settings")


@require_admin_level
@require_POST
def endpoint_update(request, endpoint_id):
    endpoint = get_object_or_404(
        WebhookEndpoint.objects.for_org(request.user.organization), pk=endpoint_id)
    try:
        webhooks.update_endpoint(
            endpoint, request.POST.get("url"), request.POST.getlist("events"),
            request.POST.get("is_active") == "on", request.user)
    except webhooks.WebhookConfigError as exc:
        return render(request, "api/settings.html",
                      _context(request, error=_(str(exc)), error_ep=endpoint.pk))
    return redirect("api_settings")


@require_admin_level
@require_POST
def endpoint_delete(request, endpoint_id):
    endpoint = get_object_or_404(
        WebhookEndpoint.objects.for_org(request.user.organization), pk=endpoint_id)
    webhooks.delete_endpoint(endpoint, request.user)
    return redirect("api_settings")


@csrf_exempt
def run_webhooks_endpoint(request):
    """Scheduler hook: retry due deliveries. Bearer `RENEWAL_JOB_TOKEN` (same as renewals)."""
    expected = os.environ.get("RENEWAL_JOB_TOKEN", "")
    if not expected:
        return JsonResponse({"detail": "not found"}, status=404)
    header = request.headers.get("Authorization", "")
    supplied = header[7:] if header.startswith("Bearer ") else ""
    if not hmac.compare_digest(supplied.encode(), expected.encode()):
        return JsonResponse({"detail": "forbidden"}, status=403)
    return JsonResponse(webhooks.deliver_due())
