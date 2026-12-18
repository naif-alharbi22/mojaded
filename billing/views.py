import hmac
import os

from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
from django.utils import timezone
from django.db.models import Q

from accounts.permissions import permission_denied_response, require_permission
from common.toast_utils import toast_response
from billing.forms import InvoiceForm
from billing.models import Invoice
from billing.renewals import run_renewals
from billing.services import (
    PaymentError,
    apply_vat,
    delete_invoice,
    mark_invoice_paid,
    zatca_qr_svg,
)
from subscriptions.models import Subscription


@require_permission("billing.view")
def billing_view(request):
    invoices = Invoice.objects.for_org(request.organization).select_related(
        "subscription", "subscription__customer"
    )

    search_query = request.GET.get("search", "")
    if search_query:
        invoices = invoices.filter(
            Q(subscription__customer__name__icontains=search_query) |
            Q(number__icontains=search_query)
        )

    context = {
        "invoices": invoices,
        "search": search_query,
    }

    if request.headers.get("HX-Request"):
        return render(request, "billing/index.html#content", context)

    return render(request, "billing/index.html", context)


@require_permission("billing.create")
def new_invoice(request):
    org = request.organization

    if request.method == "POST":
        form = InvoiceForm(request.POST, organization=org)
        if form.is_valid():
            invoice = form.save(commit=False)
            invoice.organization = org
            apply_vat(invoice)
            invoice.save()
            return toast_response("تم إنشاء الفاتورة بنجاح", type="success")
    else:
        form = InvoiceForm(organization=org, initial={
            "issue_date": timezone.localdate(),
            "due_date": timezone.localdate(),
            "status": "pending",
            "invoice_type": "subscription",
        })

    subscriptions = Subscription.objects.for_org(org).select_related("customer", "plan")

    return render(request, "billing/modal.html", {
        "form": form,
        "subscriptions": subscriptions,
        "today": timezone.localdate(),
    })


@require_permission("billing.edit")
def edit_invoice(request, invoice_id):
    org = request.organization
    invoice = Invoice.objects.for_org(org).filter(id=invoice_id).first()
    if invoice is None:
        return permission_denied_response(request, "billing.edit")

    if request.method == "POST":
        form = InvoiceForm(request.POST, instance=invoice, organization=org)
        if form.is_valid():
            invoice = form.save(commit=False)
            apply_vat(invoice)
            invoice.save()
            return toast_response("تم تحديث الفاتورة بنجاح", type="success")
    else:
        form = InvoiceForm(instance=invoice, organization=org)

    subscriptions = Subscription.objects.for_org(org).select_related("customer", "plan")

    return render(request, "billing/modal.html", {
        "form": form,
        "invoice": invoice,
        "subscriptions": subscriptions,
        "today": timezone.localdate(),
    })


@require_permission("billing.view")
def invoice_print(request, invoice_id):
    invoice = get_object_or_404(
        Invoice.objects.for_org(request.organization).select_related(
            "organization", "subscription", "subscription__customer"
        ),
        id=invoice_id,
    )
    return render(request, "billing/invoice_print.html", {
        "invoice": invoice,
        "org": request.organization,
        "qr_svg": zatca_qr_svg(invoice),
    })


@require_http_methods(["POST"])
@require_permission("billing.edit")
def mark_paid_view(request, invoice_id):
    invoice = Invoice.objects.for_org(request.organization).filter(id=invoice_id).first()
    if invoice is None:
        return permission_denied_response(request, "billing.edit")
    try:
        mark_invoice_paid(invoice)
    except PaymentError:
        return toast_response("الفاتورة مدفوعة مسبقاً", type="error", close_modal=False)
    return toast_response("تم تسجيل الدفع بنجاح", type="success", close_modal=False)


@require_http_methods(["DELETE"])
@require_permission("billing.delete")
def delete_invoice_view(request, invoice_id):
    invoice = Invoice.objects.for_org(request.organization).filter(id=invoice_id).first()
    if invoice is None:
        return permission_denied_response(request, "billing.delete")
    try:
        delete_invoice(invoice)
    except PaymentError:
        return toast_response("لا يمكن حذف فاتورة مدفوعة", type="error", close_modal=False)
    return toast_response("تم حذف الفاتورة بنجاح", type="success", close_modal=False)


@csrf_exempt
@require_http_methods(["POST"])
def run_renewals_endpoint(request):
    """Scheduler hook (e.g. Cloud Scheduler). Requires `Authorization: Bearer <RENEWAL_JOB_TOKEN>`.

    Disabled (404) when RENEWAL_JOB_TOKEN is not configured.
    """
    expected = os.environ.get("RENEWAL_JOB_TOKEN", "")
    if not expected:
        return JsonResponse({"detail": "not found"}, status=404)
    header = request.headers.get("Authorization", "")
    supplied = header[7:] if header.startswith("Bearer ") else ""
    if not hmac.compare_digest(supplied.encode(), expected.encode()):
        return JsonResponse({"detail": "forbidden"}, status=403)
    return JsonResponse(run_renewals())
