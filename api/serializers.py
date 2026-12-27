"""Plain-dict representations shared by the REST endpoints and webhook payloads."""


def money(value):
    return f"{value:.2f}"


def customer(c):
    return {
        "id": c.pk, "name": c.name, "email": c.email, "phone": c.phone,
        "vat_number": c.vat_number, "street": c.street, "building_number": c.building_number,
        "city": c.city, "postal_code": c.postal_code, "country": c.country,
        "created_at": c.created_at.isoformat(),
    }


def subscription(s):
    return {
        "id": s.pk, "customer_id": s.customer_id, "plan_id": s.plan_id,
        "plan_name": s.plan.name, "billing_cycle": s.plan.billing_cycle,
        "amount": money(s.plan.amount),
        "status": s.status.name if s.status else None,
        "start_date": s.start_date.isoformat(),
        "next_billing_date": s.next_billing_date.isoformat() if s.next_billing_date else None,
        "trial_end": s.trial_end.isoformat() if s.trial_end else None,
        "cancel_at_period_end": s.cancel_at_period_end,
        "cancelled_at": s.cancelled_at.isoformat() if s.cancelled_at else None,
        "cancellation_reason": s.cancellation_reason,
        "created_at": s.created_at.isoformat(),
    }


def metered_item(m):
    return {"id": m.pk, "plan_id": m.plan_id, "name": m.name,
            "unit_price": f"{m.unit_price:.4f}", "included_units": f"{m.included_units:.3f}",
            "is_active": m.is_active}


def usage_record(r):
    return {"id": r.pk, "subscription_id": r.subscription_id, "item_id": r.item_id,
            "quantity": f"{r.quantity:.3f}", "occurred_at": r.occurred_at.isoformat(),
            "idempotency_key": r.idempotency_key, "invoice_id": r.invoice_id,
            "created_at": r.created_at.isoformat()}


def invoice(i):
    """Invoices carry a single derived line: the stored breakdown (the system keeps
    subtotal/discount/tax per invoice rather than separate line rows)."""
    sub = i.subscription
    description = sub.plan.name if sub is not None else i.get_invoice_type_display()
    return {
        "id": i.pk, "number": i.display_number, "invoice_type": i.invoice_type,
        "customer_id": sub.customer_id if sub else None,
        "subscription_id": i.subscription_id,
        "status": i.status,
        "issue_date": i.issue_date.isoformat(), "due_date": i.due_date.isoformat(),
        "paid_at": i.paid_at.isoformat() if i.paid_at else None,
        "lines": [{
            "description": description, "quantity": 1,
            "subtotal": money(i.subtotal - i.usage_amount), "discount": money(i.discount_amount),
            "vat_rate": money(i.vat_rate), "tax": money(i.tax_amount), "total": money(i.amount),
        }] + [{
            "description": u.item_name, "type": "usage", "quantity": f"{u.billable_units:.3f}",
            "units_used": f"{u.units_used:.3f}", "included_units": f"{u.included_units:.3f}",
            "unit_price": f"{u.unit_price:.4f}", "subtotal": money(u.subtotal),
        } for u in i.usage_lines.all()],
        "subtotal": money(i.subtotal), "discount_amount": money(i.discount_amount),
        "coupon_code": i.coupon_code, "vat_rate": money(i.vat_rate),
        "tax_amount": money(i.tax_amount), "total": money(i.amount),
        "credited_amount": money(i.credited_amount), "amount_paid": money(i.amount_paid),
        "balance": money(i.balance),
        "created_at": i.created_at.isoformat(),
    }


def credit_note(n):
    return {
        "id": n.pk, "number": n.display_number, "invoice_id": n.invoice_id,
        "invoice_number": n.invoice.display_number, "reason": n.reason,
        "subtotal": money(n.subtotal), "vat_rate": money(n.vat_rate),
        "tax_amount": money(n.tax_amount), "total": money(n.amount),
        "created_at": n.created_at.isoformat(),
    }


def payment(p):
    return {
        "id": p.pk, "invoice_id": p.invoice_id, "amount": money(p.amount), "method": p.method,
        "reference": p.reference, "is_reversal": p.is_reversal, "reverses_id": p.reverses_id,
        "paid_at": p.paid_at.isoformat(), "created_at": p.created_at.isoformat(),
    }
