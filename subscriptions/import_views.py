"""Subscription CSV import + tenant data export views (MOJ-145). Owner/admin only."""
from django.http import HttpResponse
from django.shortcuts import render
from django.utils.translation import gettext as _

from activity.models import ActivityLog
from activity.services import ActivityLogService
from customers import privacy
from subscriptions import importer
from subscriptions.models import Subscription
from customers.models import Customer

KEY = "subscription_import"
PREVIEW_ERRORS = 50
TPL = "subscriptions/import.html"


def _denied(request):
    if not privacy.can_manage_privacy(request.user):
        return HttpResponse(status=403)
    return None


def _ctx(**extra):
    return {"max_rows": importer.MAX_ROWS, "max_mb": importer.MAX_BYTES // (1024 * 1024), **extra}


def _result(request, plan, **extra):
    request.session[KEY + "_errors"] = importer.error_report_csv(plan) if plan.errors else ""
    return render(request, TPL, _ctx(plan=plan, counts=plan.counts, has_errors=bool(plan.errors),
                                     errors=plan.errors[:PREVIEW_ERRORS], **extra))


def import_subscriptions(request):
    denied = _denied(request)
    if denied:
        return denied
    org = request.organization
    if request.method != "POST":
        request.session.pop(KEY, None)
        return render(request, TPL, _ctx())
    if request.POST.get("action") == "confirm":
        stored = request.session.pop(KEY, None)
        if not stored:
            return render(request, TPL, _ctx(error=_("Your upload expired. Please upload the file again.")))
        plan = importer.apply_plan(org, stored["text"].encode("utf-8"), user=request.user,
                                   ip=request.META.get("REMOTE_ADDR"), filename=stored["filename"])
        return _result(request, plan, done=True)
    upload = request.FILES.get("file")
    if upload is None:
        return render(request, TPL, _ctx(error=_("Choose a CSV file.")))
    if upload.size > importer.MAX_BYTES:
        return render(request, TPL, _ctx(error=_("The file is too large (maximum 1 MB).")))
    raw = upload.read()
    try:
        plan = importer.build_plan(org, raw)
    except importer.ImportFileError as exc:
        return render(request, TPL, _ctx(error=str(exc)))
    request.session[KEY] = {"text": raw.decode("utf-8-sig"), "filename": upload.name}
    return _result(request, plan, preview=True, filename=upload.name)


def import_error_report(request):
    denied = _denied(request)
    if denied:
        return denied
    body = request.session.get(KEY + "_errors")
    if not body:
        return HttpResponse(status=404)
    return _csv(body, "subscription-import-errors.csv")


def import_template(request):
    denied = _denied(request)
    if denied:
        return denied
    return _csv(importer.template_csv(), "subscriptions-template.csv")


def _csv(body, name):
    response = HttpResponse(body, content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{name}"'
    return response


def export_data(request, kind):
    denied = _denied(request)
    if denied:
        return denied
    org = request.organization
    if kind not in ("customers", "subscriptions"):
        return HttpResponse(status=404)
    if kind == "customers":
        body, n = importer.export_customers_csv(org), Customer.objects.for_org(org).count()
    else:
        body, n = importer.export_subscriptions_csv(org), Subscription.objects.for_org(org).count()
    ActivityLogService.log(
        org_id=org.id, action=ActivityLog.Action.EXPORTED,
        entity_type=ActivityLog.EntityType.REPORT, entity_id=org.id,
        user=request.user, ip_address=request.META.get("REMOTE_ADDR"),
        metadata={"report": f"{kind}_export", "rows": n})
    return _csv(body, f"{kind}-export.csv")
