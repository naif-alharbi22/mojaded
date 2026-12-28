"""SaaS metrics dashboard: MRR, ARR, new/churned MRR, logo churn, ARPA, NRR.

Rules
* Everything is net of VAT and in the organization's single billing currency
  (``settings.PAYMENTS_CURRENCY``); there is no per-plan currency, so nothing is
  ever summed across currencies.
* Subscription values come from the plan price normalised to a month (yearly /
  multi-month periods are divided out). Nothing here writes to any invoice.
* A subscription "bills" at date ``d`` when it has started, has not been
  cancelled, and its trial is over. For ``d`` == today it must also currently be
  in the ``active`` status (paused / expired / pending / past-due are excluded,
  matching the revenue report). Status history is not stored, so past points use
  the start / trial / cancellation dates only, and plan changes are valued at the
  current plan (no price history): expansion and contraction MRR are therefore
  not separable and NRR reflects churn only.
* Month columns are measured at month end (or today for the current month);
  "start" is the end of the previous month.
* Net revenue = invoice total minus VAT, minus credit-note total minus VAT,
  grouped by invoice issue date / credit note creation date.
"""
from decimal import Decimal

from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.utils import timezone

from billing.models import CreditNote, Invoice
from subscriptions.models import Subscription

from .metrics import normalise_monthly
from .reports import _q, write_csv

MONTHS = 12
ZERO = Decimal("0")
CSV_HEADER = ["currency", "month", "mrr", "arr", "active_subscribers", "new_mrr",
              "churned_mrr", "new_subscribers", "churned_subscribers",
              "logo_churn_percent", "arpa", "nrr_percent", "net_revenue"]


def _local_date(dt):
    return timezone.localtime(dt).date() if dt else None


def _bills(sub, d, today):
    if sub["start"] > d:
        return False
    if sub["cancelled"] is not None and sub["cancelled"] <= d:
        return False
    if sub["trial_end"] is not None and sub["trial_end"] > d:
        return False
    if d >= today and not sub["is_active"]:
        return False
    return True


def _pct(num, den):
    return _q(Decimal(num) * 100 / Decimal(den)) if den else None


def _net_by_month(org):
    out = {}
    for inv in Invoice.objects.for_org(org).only("amount", "tax_amount", "issue_date"):
        key = inv.issue_date.strftime("%Y-%m")
        out[key] = out.get(key, ZERO) + inv.amount - inv.tax_amount
    for cn in CreditNote.objects.for_org(org).only("amount", "tax_amount", "created_at"):
        key = _local_date(cn.created_at).strftime("%Y-%m")
        out[key] = out.get(key, ZERO) - (cn.amount - cn.tax_amount)
    return out


def build_saas_metrics(org, months=MONTHS, today=None):
    today = today or timezone.localdate()
    subs = []
    qs = Subscription.objects.for_org(org).select_related("status", "plan", "price_version")
    for s in qs:
        subs.append({
            "start": s.start_date,
            "cancelled": _local_date(s.cancelled_at),
            "trial_end": s.trial_end,
            "is_active": bool(s.status and s.status.name.strip().lower() == "active"),
            "mrr": normalise_monthly(s.amount, s.plan.billing_cycle, s.duration_months),
        })
    net = _net_by_month(org)
    this_month = today.replace(day=1)
    rows = []
    for i in range(months - 1, -1, -1):
        start_m = this_month - relativedelta(months=i)
        d0 = start_m - relativedelta(days=1)
        d1 = min(start_m + relativedelta(months=1) - relativedelta(days=1), today)
        before = [s for s in subs if _bills(s, d0, today)]
        after = [s for s in subs if _bills(s, d1, today)]
        before_ids = {id(s) for s in before}
        after_ids = {id(s) for s in after}
        new = [s for s in after if id(s) not in before_ids]
        lost = [s for s in before if id(s) not in after_ids]
        mrr0 = sum((s["mrr"] for s in before), ZERO)
        mrr1 = sum((s["mrr"] for s in after), ZERO)
        retained = sum((s["mrr"] for s in before if id(s) in after_ids), ZERO)
        key = start_m.strftime("%Y-%m")
        rows.append({
            "month": key, "mrr": _q(mrr1), "arr": _q(mrr1 * 12),
            "active": len(after),
            "new_mrr": _q(sum((s["mrr"] for s in new), ZERO)),
            "churned_mrr": _q(sum((s["mrr"] for s in lost), ZERO)),
            "new_count": len(new), "churned_count": len(lost),
            "logo_churn": _pct(len(lost), len(before)),
            "arpa": _q(mrr1 / len(after)) if after else _q(0),
            "nrr": _pct(retained, mrr0),
            "net_revenue": _q(net.get(key, ZERO)),
        })
    return {"currency": settings.PAYMENTS_CURRENCY, "today": today,
            "current": rows[-1], "months": rows}


def csv_rows(report):
    def f(v):
        return "" if v is None else v
    cur = report["currency"]
    for r in report["months"]:
        yield [cur, r["month"], r["mrr"], r["arr"], r["active"], r["new_mrr"],
               r["churned_mrr"], r["new_count"], r["churned_count"], f(r["logo_churn"]),
               r["arpa"], f(r["nrr"]), r["net_revenue"]]


def write_saas_metrics_csv(response, report):
    return write_csv(response, CSV_HEADER, csv_rows(report))
