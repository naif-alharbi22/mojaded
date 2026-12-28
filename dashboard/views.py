from django.utils.translation import gettext as _, gettext_lazy as _l
from datetime import timedelta

from dateutil.relativedelta import relativedelta
from django.db.models import Count, Sum
from django.db.models.functions import Coalesce
from accounts.permissions import permission_denied_response, require_permission
from django.shortcuts import render
from django.utils import timezone

from activity.models import ActivityLog
from billing.models import CreditNote, Invoice
from customers.models import Customer
from subscriptions.models import Subscription

from .metrics import dashboard_metrics


WEEKDAY_NAMES_AR = [
    _l("Monday"), _l("Tuesday"), _l("Wednesday"), _l("Thursday"),
    _l("Friday"), _l("Saturday"), _l("Sunday"),
]


def _pct_change(current, previous):
    if not previous:
        return None
    return round(((current - previous) / previous) * 100, 1)


@require_permission("subscriptions.view")
def view_dashboard(request):
    org = request.organization
    if org is None:
        return permission_denied_response(request, "subscriptions.view")
    now = timezone.now()
    today = timezone.localdate()

    this_month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_month_start = this_month_start - relativedelta(months=1)

    subs = Subscription.objects.for_org(org)
    invoices = Invoice.objects.for_org(org)

    total_subscriptions = subs.count()
    total_subscriptions_last = subs.filter(created_at__lt=this_month_start).count()

    active_subscriptions = subs.filter(status__name__iexact="active").count()
    active_subscriptions_last = subs.filter(
        status__name__iexact="active",
        created_at__lt=this_month_start,
    ).count()
    monthly_revenue = subs.filter(
        status__name__iexact="active",
        updated_at__gte=this_month_start,
    ).aggregate(total=Sum(Coalesce("price_version__amount", "plan__amount")))["total"] or 0

    last_month_revenue = invoices.filter(
        status="paid",
        paid_at__gte=last_month_start,
        paid_at__lt=this_month_start,
    ).aggregate(total=Sum("amount"))["total"] or 0
    # Credit notes issued in the window reduce recognised revenue.
    last_month_revenue -= CreditNote.objects.for_org(org).filter(
        invoice__status__in=["paid", "credited"],
        created_at__gte=last_month_start, created_at__lt=this_month_start,
    ).aggregate(total=Sum("amount"))["total"] or 0

    current_month_subs = subs.filter(created_at__gte=this_month_start).count()
    last_month_subs_new = subs.filter(
        created_at__gte=last_month_start,
        created_at__lt=this_month_start,
    ).count()

    week_start = today - timedelta(days=6)
    weekly_counts = {
        row["created_at__date"]: row["c"]
        for row in subs.filter(created_at__date__gte=week_start)
        .values("created_at__date")
        .annotate(c=Count("id"))
    }
    recent_logs = (
        ActivityLog.objects
        .filter(org_id=org.id)
        .select_related("user")
        [:8]
    )

    weekly_chart = [
        {
            "label": WEEKDAY_NAMES_AR[(week_start + timedelta(days=i)).weekday()],
            "value": weekly_counts.get(week_start + timedelta(days=i), 0),
        }
        for i in range(7)
    ]

    context = {
        "recent_logs": recent_logs,
        "total_subscriptions": total_subscriptions,
        "total_subscriptions_delta": _pct_change(total_subscriptions, total_subscriptions_last),
        "monthly_revenue": monthly_revenue,
        "monthly_revenue_delta": _pct_change(monthly_revenue, last_month_revenue),
        "active_subscriptions": active_subscriptions,
        "active_subscriptions_delta": _pct_change(active_subscriptions, active_subscriptions_last),
        "current_month_subs": current_month_subs,
        "current_month_subs_delta": _pct_change(current_month_subs, last_month_subs_new),
        "weekly_chart": weekly_chart,
        **dashboard_metrics(org),
    }

    return render(request, "dashboard/dashboard.html", context)


@require_permission("billing.view")
def reports_view(request):
    from .reports import build_report
    org = request.organization
    if org is None:
        return permission_denied_response(request, "billing.view")
    return render(request, "dashboard/reports.html", {"report": build_report(org)})


def _csv_export(request, filename, header, rows_fn):
    from django.http import HttpResponse
    from .reports import write_csv
    org = request.organization
    if org is None:
        return permission_denied_response(request, "billing.view")
    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="{filename}"'
    return write_csv(resp, header, rows_fn(org))


@require_permission("billing.view")
def export_subscriptions_csv(request):
    from . import reports
    return _csv_export(request, "subscriptions.csv", reports.SUBSCRIPTION_HEADER, reports.subscription_rows)


@require_permission("billing.view")
def export_invoices_csv(request):
    from . import reports
    return _csv_export(request, "invoices.csv", reports.INVOICE_HEADER, reports.invoice_rows)


@require_permission("billing.view")
def revenue_view(request):
    from .revenue import build_revenue_report
    org = request.organization
    if org is None:
        return permission_denied_response(request, "billing.view")
    return render(request, "dashboard/revenue.html", {"report": build_revenue_report(org)})


@require_permission("billing.view")
def export_revenue_csv(request):
    from django.http import HttpResponse
    from activity.services import ActivityLogService
    from .revenue import build_revenue_report, write_revenue_csv
    org = request.organization
    if org is None:
        return permission_denied_response(request, "billing.view")
    report = build_revenue_report(org)
    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = 'attachment; filename="revenue-metrics.csv"'
    write_revenue_csv(resp, report)
    ActivityLogService.log(
        org_id=org.id, action=ActivityLog.Action.EXPORTED,
        entity_type=ActivityLog.EntityType.REPORT, entity_id=org.id,
        user=request.user, ip_address=request.META.get("REMOTE_ADDR"),
        metadata={"report": "revenue_metrics", "rows": len(report["months"])},
    )
    return resp


def _ar_log(request, org, report, action):
    from activity.services import ActivityLogService
    ActivityLogService.log(
        org_id=org.id, action=ActivityLog.Action.EXPORTED,
        entity_type=ActivityLog.EntityType.REPORT, entity_id=org.id,
        user=request.user, ip_address=request.META.get("REMOTE_ADDR"),
        metadata={"report": "ar_aging", "action": action,
                  "filters": {"as_of": report["as_of"].isoformat()},
                  "rows": sum(len(t["rows"]) for t in report["tables"])},
    )


@require_permission("billing.view")
def ar_aging_view(request):
    from .ar_aging import build_ar_aging, parse_as_of
    org = request.organization
    if org is None:
        return permission_denied_response(request, "billing.view")
    report = build_ar_aging(org, parse_as_of(request.GET.get("as_of")))
    _ar_log(request, org, report, "view")
    return render(request, "dashboard/ar_aging.html", {"report": report})


@require_permission("billing.view")
def export_ar_aging_csv(request):
    from django.http import HttpResponse
    from .ar_aging import build_ar_aging, parse_as_of, write_ar_csv
    org = request.organization
    if org is None:
        return permission_denied_response(request, "billing.view")
    report = build_ar_aging(org, parse_as_of(request.GET.get("as_of")))
    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = 'attachment; filename="ar-aging.csv"'
    write_ar_csv(resp, report)
    _ar_log(request, org, report, "export")
    return resp


def _statement_log(request, org, st, action):
    from activity.services import ActivityLogService
    ActivityLogService.log(
        org_id=org.id, action=ActivityLog.Action.EXPORTED,
        entity_type=ActivityLog.EntityType.CLIENT, entity_id=st["customer"].id,
        user=request.user, ip_address=request.META.get("REMOTE_ADDR"),
        metadata={"report": "customer_statement", "action": action,
                  "customer": st["customer"].name,
                  "date_from": st["date_from"].isoformat(),
                  "date_to": st["date_to"].isoformat(),
                  "rows": len(st["rows"])},
    )


def _statement(request, customer_id):
    from django.shortcuts import get_object_or_404
    from .statement import build_statement, parse_date
    org = request.organization
    if org is None:
        return None, None
    customer = get_object_or_404(Customer, pk=customer_id, organization=org)
    st = build_statement(org, customer, parse_date(request.GET.get("date_from")),
                         parse_date(request.GET.get("date_to")))
    return org, st


@require_permission("billing.view")
def customer_statement_view(request, customer_id):
    org, st = _statement(request, customer_id)
    if org is None:
        return permission_denied_response(request, "billing.view")
    _statement_log(request, org, st, "view")
    return render(request, "dashboard/statement.html", {"st": st})


@require_permission("billing.view")
def export_customer_statement_csv(request, customer_id):
    from django.http import HttpResponse
    from .statement import write_statement_csv
    org, st = _statement(request, customer_id)
    if org is None:
        return permission_denied_response(request, "billing.view")
    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="statement-{st["customer"].id}.csv"'
    write_statement_csv(resp, st)
    _statement_log(request, org, st, "export")
    return resp


def _vat_log(request, org, report, kind, action):
    from activity.services import ActivityLogService
    ActivityLogService.log(
        org_id=org.id, action=ActivityLog.Action.EXPORTED,
        entity_type=ActivityLog.EntityType.REPORT, entity_id=org.id,
        user=request.user, ip_address=request.META.get("REMOTE_ADDR"),
        metadata={"report": "vat_summary", "action": action,
                  "filters": {"period": kind, "start": report["start"].isoformat(),
                              "end": report["end"].isoformat()},
                  "rows": len(report["rows"])},
    )


@require_permission("billing.view")
def vat_summary_view(request):
    from django.utils import timezone

    from .vat_summary import build_vat_summary, resolve_period_checked
    org = request.organization
    if org is None:
        return permission_denied_response(request, "billing.view")
    kind, start, end, valid = resolve_period_checked(request.GET)
    report = build_vat_summary(org, start, end)
    _vat_log(request, org, report, kind, "view")
    year_now = timezone.localdate().year
    return render(request, "dashboard/vat_summary.html", {
        "report": report, "kind": kind, "valid": valid,
        "month_value": start.strftime("%Y-%m") if kind == "month" else "",
        "quarter_year": start.year if kind == "quarter" else year_now,
        "quarter_num": (start.month - 1) // 3 + 1,
        "years": range(year_now + 1, year_now - 8, -1),
        "quarters": (1, 2, 3, 4)})


@require_permission("billing.view")
def vat_summary_print_view(request):
    from .vat_summary import build_vat_summary, resolve_period
    org = request.organization
    if org is None:
        return permission_denied_response(request, "billing.view")
    kind, start, end = resolve_period(request.GET)
    report = build_vat_summary(org, start, end)
    _vat_log(request, org, report, kind, "print")
    return render(request, "dashboard/vat_summary_print.html", {"report": report, "org": org})


@require_permission("billing.view")
def export_vat_summary_csv(request):
    from django.http import HttpResponse
    from .vat_summary import build_vat_summary, resolve_period, write_vat_csv
    org = request.organization
    if org is None:
        return permission_denied_response(request, "billing.view")
    kind, start, end = resolve_period(request.GET)
    report = build_vat_summary(org, start, end)
    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = 'attachment; filename="vat-summary.csv"'
    write_vat_csv(resp, report)
    _vat_log(request, org, report, kind, "export")
    return resp


def _audit_forbidden(request):
    from django.shortcuts import render as _render
    return _render(request, "access_denied.html", {
        "permission": "billing.credit",
        "message": _("You do not have permission to perform this action")}, status=403)


def _audit_guard(view):
    """Audit trail is restricted to roles holding billing.credit (admin/finance); real 403."""
    from functools import wraps

    from accounts.permissions import has_permission

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if request.organization is None or not has_permission(request.user, "billing.credit"):
            return _audit_forbidden(request)
        return view(request, *args, **kwargs)
    return wrapper


@_audit_guard
def audit_view(request):
    from django.core.paginator import Paginator
    from django.contrib.auth import get_user_model

    from activity import audit
    org = request.organization
    f = audit.parse_filters(request.GET)
    page = Paginator(audit.audit_queryset(org, f), 25).get_page(request.GET.get("page"))
    page.object_list = audit.decorate(page.object_list)
    query = request.GET.copy()
    query.pop("page", None)
    return render(request, "dashboard/audit.html", {
        "page": page, "f": f, "query": query.urlencode(),
        "actions": [(a.value, a.label) for a in audit.INVOICE_ACTIONS],
        "actors": get_user_model().objects.filter(organization=org).order_by("username"),
    })


@_audit_guard
def export_audit_csv(request):
    from django.http import HttpResponse

    from activity import audit
    from activity.services import ActivityLogService
    from .reports import write_csv
    org = request.organization
    f = audit.parse_filters(request.GET)
    qs = audit.audit_queryset(org, f)
    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = 'attachment; filename="invoice-audit.csv"'
    write_csv(resp, audit.CSV_HEADER, audit.csv_rows(qs.iterator()))
    ActivityLogService.log(
        org_id=org.id, action=ActivityLog.Action.EXPORTED,
        entity_type=ActivityLog.EntityType.REPORT, entity_id=org.id,
        user=request.user, ip_address=request.META.get("REMOTE_ADDR"),
        metadata={"report": "invoice_audit", "filters": {
            k: str(v) for k, v in f.items() if v}},
    )
    return resp


def _doc_export_log(request, org, f, count):
    from activity.services import ActivityLogService
    ActivityLogService.log(
        org_id=org.id, action=ActivityLog.Action.EXPORTED,
        entity_type=ActivityLog.EntityType.REPORT, entity_id=org.id,
        user=request.user, ip_address=request.META.get("REMOTE_ADDR"),
        metadata={"report": "invoice_credit_note_export",
                  "filters": {"start": f["start"].isoformat() if f["start"] else "",
                              "end": f["end"].isoformat() if f["end"] else "",
                              "type": f["type"], "status": f["status"]},
                  "rows": count},
    )


@require_permission("billing.view")
def doc_export_view(request):
    from .doc_export import parse_filters
    org = request.organization
    if org is None:
        return permission_denied_response(request, "billing.view")
    f = parse_filters(request.GET)
    return render(request, "dashboard/doc_export.html", {
        "f": f, "statuses": Invoice.STATUS_CHOICES, "invalid_range": not f["valid"],
        "query": request.GET.urlencode()})


@require_permission("billing.view")
def export_documents_csv(request):
    from django.http import HttpResponse
    from .doc_export import parse_filters, write_csv
    org = request.organization
    if org is None:
        return permission_denied_response(request, "billing.view")
    f = parse_filters(request.GET)
    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = 'attachment; filename="invoices-credit-notes.csv"'
    count = write_csv(resp, f, org)
    _doc_export_log(request, org, f, count)
    return resp


def _renewals_log(request, org, report, action):
    from activity.services import ActivityLogService
    ActivityLogService.log(
        org_id=org.id, action=ActivityLog.Action.EXPORTED,
        entity_type=ActivityLog.EntityType.REPORT, entity_id=org.id,
        user=request.user, ip_address=request.META.get("REMOTE_ADDR"),
        metadata={"report": "upcoming_renewals", "action": action,
                  "filters": {"days": report["days"]}, "rows": len(report["rows"])},
    )


@require_permission("billing.view")
def renewals_view(request):
    from .renewals_report import build_renewals
    org = request.organization
    if org is None:
        return permission_denied_response(request, "billing.view")
    report = build_renewals(org)
    _renewals_log(request, org, report, "view")
    return render(request, "dashboard/renewals.html", {"report": report})


@require_permission("billing.view")
def export_renewals_csv(request):
    from django.http import HttpResponse
    from .renewals_report import build_renewals, write_renewals_csv
    org = request.organization
    if org is None:
        return permission_denied_response(request, "billing.view")
    report = build_renewals(org)
    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = 'attachment; filename="upcoming-renewals.csv"'
    write_renewals_csv(resp, report)
    _renewals_log(request, org, report, "export")
    return resp


def _saas_log(request, org, action):
    from activity.services import ActivityLogService
    ActivityLogService.log(
        org_id=org.id, action=ActivityLog.Action.EXPORTED,
        entity_type=ActivityLog.EntityType.REPORT, entity_id=org.id,
        user=request.user, ip_address=request.META.get("REMOTE_ADDR"),
        metadata={"report": "saas_metrics", "action": action},
    )


@require_permission("billing.view")
def saas_metrics_view(request):
    from .saas_metrics import build_saas_metrics
    org = request.organization
    if org is None:
        return permission_denied_response(request, "billing.view")
    return render(request, "dashboard/saas_metrics.html", {"report": build_saas_metrics(org)})


@require_permission("billing.view")
def export_saas_metrics_csv(request):
    from django.http import HttpResponse
    from .saas_metrics import build_saas_metrics, write_saas_metrics_csv
    org = request.organization
    if org is None:
        return permission_denied_response(request, "billing.view")
    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = 'attachment; filename="saas-metrics.csv"'
    write_saas_metrics_csv(resp, build_saas_metrics(org))
    _saas_log(request, org, "export")
    return resp


def _revrec_report(request, org):
    from .revenue_recognition import build_report, parse_month
    return build_report(org, parse_month(request.GET.get("from")), parse_month(request.GET.get("to")))


@require_permission("billing.view")
def revenue_recognition_view(request):
    org = request.organization
    if org is None:
        return permission_denied_response(request, "billing.view")
    return render(request, "dashboard/revenue_recognition.html",
                  {"report": _revrec_report(request, org)})


@require_permission("billing.view")
def export_revenue_recognition_csv(request):
    from django.http import HttpResponse
    from activity.services import ActivityLogService
    from .revenue_recognition import write_csv_report
    org = request.organization
    if org is None:
        return permission_denied_response(request, "billing.view")
    report = _revrec_report(request, org)
    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = 'attachment; filename="revenue-recognition.csv"'
    write_csv_report(resp, report)
    ActivityLogService.log(
        org_id=org.id, action=ActivityLog.Action.EXPORTED,
        entity_type=ActivityLog.EntityType.REPORT, entity_id=org.id,
        user=request.user, ip_address=request.META.get("REMOTE_ADDR"),
        metadata={"report": "revenue_recognition", "action": "export",
                  "filters": {"from": report["start"].strftime("%Y-%m"),
                              "to": report["end"].strftime("%Y-%m")},
                  "rows": len(report["rows"])},
    )
    return resp
