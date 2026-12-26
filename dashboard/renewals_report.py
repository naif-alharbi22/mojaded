"""Upcoming renewals and revenue-at-risk report.

Renewals: active subscriptions whose next billing date falls in the next
``WINDOW_DAYS`` days. The expected amount mirrors ``billing.services.create_invoice``
(add-ons, coupon discount, subscription credit, then VAT by the customer's VAT
treatment) but never mutates anything. Subscriptions that are scheduled to
cancel or pause at period end will not be invoiced and are excluded.

Revenue at risk: outstanding balance (``Invoice.balance``) of open invoices that
belong to ``past_due`` subscriptions, the same figure the AR aging report uses.
"""
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.utils import timezone

from billing.models import Invoice
from billing.services import compute_vat
from subscriptions.models import Subscription

from .reports import _q, write_csv

WINDOW_DAYS = 30
OPEN_STATUSES = ("pending", "partially_paid", "overdue")
CSV_HEADER = ["currency", "customer", "plan", "status", "renewal_date", "net", "vat", "total"]
ZERO = Decimal("0.00")


def expected_invoice(sub):
    """(net, vat, total) the next invoice for ``sub`` would carry."""
    subtotal = Decimal(sub.total_amount or 0)
    coupon = sub.coupon
    if coupon is not None and coupon.covers_cycle(sub.coupon_cycles_used):
        discount = coupon.discount_for(subtotal)
        if discount > 0:
            subtotal -= discount
    credit = min(sub.credit_balance or ZERO, subtotal)
    if credit > 0:
        subtotal -= credit
    treatment = sub.customer.vat_treatment
    rate = sub.organization.vat_rate if treatment == "standard" else Decimal("0")
    tax, total = compute_vat(subtotal, rate)
    return total - tax, tax, total


def build_renewals(org, today=None, days=WINDOW_DAYS):
    today = today or timezone.localdate()
    end = today + timedelta(days=days)
    subs = (
        Subscription.objects.filter(
            organization=org, status__name__iexact="active",
            next_billing_date__gte=today, next_billing_date__lte=end,
            cancel_at_period_end=False, pause_at_period_end=False,
        )
        .select_related("customer", "plan", "status", "organization", "coupon")
        .prefetch_related("subscription_addons__addon")
        .order_by("next_billing_date", "id")
    )
    rows, total = [], ZERO
    for s in subs:
        net, vat, tot = expected_invoice(s)
        rows.append({"customer": s.customer.name, "plan": s.plan.name,
                     "status": s.status.name, "date": s.next_billing_date,
                     "net": _q(net), "vat": _q(vat), "total": _q(tot)})
        total += _q(tot)
    at_risk, count = ZERO, 0
    invoices = Invoice.objects.filter(
        organization=org, status__in=OPEN_STATUSES,
        subscription__status__name__iexact="past_due",
    )
    for inv in invoices:
        if inv.balance > 0:
            at_risk += _q(inv.balance)
            count += 1
    return {"today": today, "end": end, "days": days, "currency": settings.PAYMENTS_CURRENCY,
            "rows": rows, "renewal_total": total, "at_risk_total": at_risk,
            "at_risk_invoices": count}


def csv_rows(report):
    cur = report["currency"]
    for r in report["rows"]:
        yield [cur, r["customer"], r["plan"], r["status"], r["date"], r["net"], r["vat"], r["total"]]
    yield [cur, "TOTAL", "", "", "", "", "", report["renewal_total"]]
    yield [cur, "AT_RISK_PAST_DUE", "", "past_due", "", "", "", report["at_risk_total"]]


def write_renewals_csv(response, report):
    return write_csv(response, CSV_HEADER, csv_rows(report))
