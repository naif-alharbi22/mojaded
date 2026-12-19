"""Subscription metrics (MRR/ARR/churn) and CSV export helpers.

MRR normalisation: a subscription's ``amount`` is billed once per period of
``duration_months`` (monthly) or ``duration_months`` years (yearly), so
monthly value = amount / period_months.
"""
import csv
from decimal import ROUND_HALF_UP, Decimal

from dateutil.relativedelta import relativedelta
from django.db.models import Sum
from django.utils import timezone

from billing.models import CreditNote, Invoice
from subscriptions.models import Subscription

TWO = Decimal("0.01")
_FORMULA_CHARS = ("=", "+", "-", "@", "\t", "\r")


def _q(value):
    return Decimal(value).quantize(TWO, rounding=ROUND_HALF_UP)


def monthly_value(sub):
    """Subscription amount normalised to a monthly figure (Decimal)."""
    duration = sub.duration_months or 1
    months = duration * 12 if sub.plan.billing_cycle == "yearly" else duration
    return Decimal(sub.amount or 0) / Decimal(months)


def _month_start(d):
    return d.replace(day=1)


def build_report(org, months=6, today=None):
    today = today or timezone.localdate()
    subs = list(
        Subscription.objects.for_org(org).select_related("status", "plan")
    )
    active = [s for s in subs if s.status and s.status.name.lower() == "active"]
    mrr = sum((monthly_value(s) for s in active), Decimal("0"))
    this_month = _month_start(today)

    by_plan = {}
    for s in active:
        name = s.plan.name if s.plan else ""
        row = by_plan.setdefault(name, {"plan": name, "count": 0, "mrr": Decimal("0")})
        row["count"] += 1
        row["mrr"] += monthly_value(s)
    revenue_by_plan = sorted(
        ({**r, "mrr": _q(r["mrr"]), "arr": _q(r["mrr"] * 12)} for r in by_plan.values()),
        key=lambda r: (-r["mrr"], r["plan"]),
    )

    def created(s):
        return s.created_at.date()

    def cancelled(s):
        return timezone.localtime(s.cancelled_at).date() if s.cancelled_at else None

    monthly = []
    for i in range(months - 1, -1, -1):
        start = this_month - relativedelta(months=i)
        end = start + relativedelta(months=1)
        at_start = sum(
            1 for s in subs
            if created(s) < start and (cancelled(s) is None or cancelled(s) >= start)
        )
        new = sum(1 for s in subs if start <= created(s) < end)
        churned = sum(1 for s in subs if cancelled(s) and start <= cancelled(s) < end)
        rate = _q(Decimal(churned) * 100 / at_start) if at_start else None
        monthly.append({
            "month": start.strftime("%Y-%m"), "start_active": at_start,
            "new": new, "churned": churned, "churn_rate": rate,
        })

    new_this = sum(1 for s in subs if created(s) >= this_month)
    churned_this = sum(1 for s in subs if cancelled(s) and cancelled(s) >= this_month)
    return {
        "mrr": _q(mrr), "arr": _q(mrr * 12),
        "active_count": len(active), "new_count": new_this,
        "churned_count": churned_this, "total_count": len(subs),
        "monthly": monthly, "revenue_by_plan": revenue_by_plan,
        "collected_this_month": _collected(org, this_month),
    }


def _collected(org, month_start):
    paid = Invoice.objects.for_org(org).filter(
        status__in=["paid", "credited"], paid_at__date__gte=month_start,
    ).aggregate(t=Sum("amount"))["t"] or Decimal("0")
    credits = CreditNote.objects.for_org(org).filter(
        invoice__status__in=["paid", "credited"], created_at__date__gte=month_start,
    ).aggregate(t=Sum("amount"))["t"] or Decimal("0")
    return _q(paid - credits)


def csv_safe(value):
    """Neutralise spreadsheet formula injection; csv module handles quoting."""
    if value is None:
        return ""
    text = str(value)
    if text.startswith(_FORMULA_CHARS):
        return "'" + text
    return text


def write_csv(response, header, rows):
    response.write("\ufeff")  # BOM so Excel reads UTF-8 (Arabic) correctly
    writer = csv.writer(response)
    writer.writerow(header)
    for row in rows:
        writer.writerow([csv_safe(v) for v in row])
    return response


def subscription_rows(org):
    qs = Subscription.objects.for_org(org).select_related("customer", "plan", "status").order_by("id")
    for s in qs:
        yield [
            s.id, s.customer.name, s.plan.name if s.plan else "",
            s.status.name if s.status else "", s.subscription_type, s.amount,
            _q(monthly_value(s)), s.start_date, s.next_billing_date or "",
            s.cancelled_at.date() if s.cancelled_at else "",
        ]


SUBSCRIPTION_HEADER = [
    "id", "customer", "plan", "status", "cycle", "amount",
    "monthly_value", "start_date", "next_billing_date", "cancelled_on",
]


def invoice_rows(org):
    qs = Invoice.objects.for_org(org).select_related("subscription__customer").order_by("id")
    for i in qs:
        cust = i.subscription.customer.name if i.subscription and i.subscription.customer_id else ""
        yield [
            i.display_number, cust, i.invoice_type, i.status, i.subtotal,
            i.discount_amount, i.tax_amount, i.amount, i.issue_date, i.due_date,
            i.paid_at.date() if i.paid_at else "",
        ]


INVOICE_HEADER = [
    "number", "customer", "type", "status", "subtotal", "discount",
    "tax", "total", "issue_date", "due_date", "paid_on",
]
