from billing.models import Invoice
from django.utils import timezone
from dateutil.relativedelta import relativedelta
from django.db import transaction
from subscriptions.models import SubscriptionStatus


class PaymentError(Exception):
    pass

@transaction.atomic
def create_invoice(subscription):
    return Invoice.objects.create(
        organization=subscription.organization,
        subscription=subscription,
        amount=subscription.total_amount,
        issue_date=timezone.now().date(),
        due_date=subscription.next_billing_date,
    )


@transaction.atomic
def mark_invoice_paid(invoice):

    if invoice.status == "paid":
        raise PaymentError("Invoice already paid")
    
    invoice.status = "paid"
    invoice.paid_at = timezone.now()
    invoice.save()

    subscription = invoice.subscription
    if subscription is None:
        return invoice

    statuses = SubscriptionStatus.objects.filter(name__iexact="active")
    active = (
        statuses.filter(Organization_id=invoice.organization_id).first()
        or statuses.filter(Organization__isnull=True).first()
    )
    if active is not None:
        subscription.status = active

    cycle = subscription.plan.billing_cycle if subscription.plan else subscription.subscription_type
    base = subscription.next_billing_date or timezone.localdate()
    if cycle == "monthly":
        subscription.next_billing_date = base + relativedelta(months=1)
    elif cycle == "yearly":
        subscription.next_billing_date = base + relativedelta(years=1)

    subscription.save()

    return invoice
