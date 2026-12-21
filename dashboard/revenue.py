"""Revenue metrics report: MRR, ARPA, new/churned subscriptions, logo churn.

Figures are net (ex-VAT) in SAR: they come from the plan price, never from
invoices, so VAT and credit notes cannot change MRR. Only subscriptions in
the ``active`` status and past their trial count towards MRR; trial,
cancelled, expired, paused, etc. are excluded.
"""
from decimal import ROUND_HALF_UP, Decimal

from dateutil.relativedelta import relativedelta
from django.utils import timezone

from subscriptions.models import Subscription

from .metrics import normalise_monthly
from .reports import _q, write_csv

MONTHS = 12
CSV_HEADER = ["month", "mrr", "active_at_month_end", "arpa", "new", "churned", "logo_churn_percent"]
CURRENCY = "SAR"


def _is_billing(sub, today):
    if not sub.status or sub.status.name.strip().lower() != "active":
        return False
    return not (sub.trial_end and sub.trial_end > today)


def _mrr_of(subs):
    return sum(
        (normalise_monthly(s.plan.amount, s.plan.billing_cycle, s.duration_months) for s in subs),
        Decimal("0"),
    )


def build_revenue_report(org, months=MONTHS, today=None):
    today = today or timezone.localdate()
    subs = list(Subscription.objects.for_org(org).select_related("status", "plan"))
    live = [s for s in subs if _is_billing(s, today)]
    mrr = _mrr_of(live)
    arpa = _q(mrr / len(live)) if live else Decimal("0.00")

    def created(s):
        return timezone.localtime(s.created_at).date()

    def cancelled(s):
        return timezone.localtime(s.cancelled_at).date() if s.cancelled_at else None

    this_month = today.replace(day=1)
    rows = []
    for i in range(months - 1, -1, -1):
        start = this_month - relativedelta(months=i)
        end = start + relativedelta(months=1)
        at_start = sum(1 for s in subs if created(s) < start and (cancelled(s) is None or cancelled(s) >= start))
        new = sum(1 for s in subs if start <= created(s) < end)
        churned = sum(1 for s in subs if cancelled(s) and start <= cancelled(s) < end)
        at_end = sum(1 for s in subs if created(s) < end and (cancelled(s) is None or cancelled(s) >= end))
        rows.append({
            "month": start.strftime("%Y-%m"),
            "new": new,
            "churned": churned,
            "active_at_end": at_end,
            "logo_churn": (Decimal(churned) * 100 / at_start).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP) if at_start else None,
        })
    # Current MRR is point-in-time; historical MRR is not reconstructable
    # without a plan-price history, so only the current month carries it.
    for r in rows:
        r["mrr"] = _q(mrr) if r["month"] == this_month.strftime("%Y-%m") else None
        r["arpa"] = arpa if r["mrr"] is not None else None
    cur = rows[-1]
    return {
        "currency": CURRENCY,
        "mrr": _q(mrr), "arpa": arpa, "active_count": len(live),
        "new_this_month": cur["new"], "churned_this_month": cur["churned"],
        "logo_churn": cur["logo_churn"], "months": rows,
    }


def csv_rows(report):
    for r in report["months"]:
        yield [
            r["month"], "" if r["mrr"] is None else r["mrr"], r["active_at_end"],
            "" if r["arpa"] is None else r["arpa"], r["new"], r["churned"],
            "" if r["logo_churn"] is None else r["logo_churn"],
        ]


def write_revenue_csv(response, report):
    return write_csv(response, CSV_HEADER, csv_rows(report))
