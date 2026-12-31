import logging
import hmac
import os

from django.conf import settings
from django.http import Http404, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.csrf import csrf_exempt
from django.urls import reverse
from django.views.decorators.http import require_http_methods
from django.utils import timezone
from django.utils.translation import gettext as _
from django.db import transaction
from django.db.models import Q

from accounts.permissions import permission_denied_response, require_permission
from common.toast_utils import toast_response
from billing.forms import CreditNoteForm, InvoiceForm, PaymentForm
from billing.models import CreditNote, Invoice, Payment, Refund
from billing import pdf
from billing.audit import log_invoice
from billing.renewals import run_renewals
from billing.sharing import ShareError, resolve_token, send_document, KIND_INVOICE
from billing.services import (
    PaymentError,
    SellerDetailsError,
    apply_vat,
    ensure_seller_ready,
    create_credit_note,
    record_issued,
    mark_invoice_paid,
    record_payment,
    reverse_payment,
    ZATCA_CREDIT_NOTE_TYPE_CODE,
    zatca_qr_svg,
)
from billing.payment_health import payment_health
from billing import cards, payments, portal, refunds
from accounts.throttle import client_ip as throttle_client_ip
from customers.models import Customer
from billing.zatca import generate_document
from activity.models import ActivityLog
from activity.services import ActivityLogService
from subscriptions.models import Plan, Subscription
from subscriptions import services as subscription_services
from subscriptions.services import SubscriptionError, request_plan_change

logger = logging.getLogger(__name__)


@require_permission("billing.view")
def billing_view(request):
    invoices = Invoice.objects.for_org(request.organization).select_related(
        "subscription", "subscription__customer"
    ).prefetch_related("credit_notes", "payments")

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


def log_seller_blocked(org, user, error):
    from activity.models import ActivityLog
    from activity.services import ActivityLogService
    ActivityLogService.log(
        org_id=org.pk, action=ActivityLog.Action.FAILED, entity_type=ActivityLog.EntityType.INVOICE,
        entity_id=0, user=user, metadata={"attempted": "issue", "error": error},
    )


@require_permission("billing.create")
def new_invoice(request):
    org = request.organization
    seller_blocked = False

    if request.method == "POST":
        data = request.POST
        if "vat_treatment" not in data:
            # No explicit choice: inherit the customer's VAT treatment (never silently 15%).
            sub = Subscription.objects.for_org(org).select_related("customer").filter(
                pk=data.get("subscription") or None).first() if str(data.get("subscription") or "").isdigit() else None
            if sub is not None:
                data = data.copy()
                data["vat_treatment"] = sub.customer.vat_treatment
                if not data.get("vat_exemption_reason"):
                    data["vat_exemption_reason"] = sub.customer.vat_exemption_reason
        form = InvoiceForm(data, organization=org)
        if form.is_valid():
            invoice = form.save(commit=False)
            invoice.organization = org
            try:
                ensure_seller_ready(org)
            except SellerDetailsError as exc:
                log_seller_blocked(org, request.user, str(exc))
                form.add_error(None, _(str(exc)))
                seller_blocked = True
            else:
                apply_vat(invoice)
                with transaction.atomic():
                    invoice.save()
                    record_issued(invoice, request.user)
                return toast_response(_("Invoice created successfully"), type="success")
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
        "seller_blocked": seller_blocked,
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


@require_permission("billing.view")
def credit_note_print(request, note_id):
    note = get_object_or_404(
        CreditNote.objects.filter(organization=request.organization).select_related(
            "organization", "invoice", "invoice__subscription", "invoice__subscription__customer"
        ),
        id=note_id,
    )
    return render(request, "billing/credit_note_print.html", {
        "note": note,
        "invoice": note.invoice,
        "org": request.organization,
        "type_code": ZATCA_CREDIT_NOTE_TYPE_CODE,
        "qr_svg": zatca_qr_svg(note),
    })


@require_http_methods(["POST"])
@require_permission("billing.edit")
def mark_paid_view(request, invoice_id):
    invoice = Invoice.objects.for_org(request.organization).filter(id=invoice_id).first()
    if invoice is None:
        return permission_denied_response(request, "billing.edit")
    try:
        mark_invoice_paid(invoice, user=request.user)
    except PaymentError:
        return toast_response(_("Cannot mark as paid: the invoice is already paid or cancelled"), type="error", close_modal=False)
    return toast_response(_("Payment recorded successfully"), type="success", close_modal=False)


def _payments_modal(request, invoice, form, status=200):
    invoice = Invoice.objects.for_org(request.organization).get(pk=invoice.pk)
    return render(request, "billing/payments_modal.html", {
        "form": form, "invoice": invoice,
        "payments": invoice.payments.select_related("created_by", "reversal"),
    }, status=status)


@require_http_methods(["POST"])
@require_permission("billing.edit")
def retry_payment_view(request, invoice_id):
    """Manual "retry now": start a fresh payment attempt and notify the customer."""
    from billing.retries import RetryError, retry_now
    invoice = Invoice.objects.for_org(request.organization).filter(id=invoice_id).first()
    if invoice is None:
        raise Http404
    try:
        retry = retry_now(invoice, request.user)
    except RetryError as exc:
        return toast_response(_(str(exc)), type="error", close_modal=False)
    if retry.outcome == "failed":
        return toast_response(_("Retry could not start a payment attempt"), type="error", close_modal=False)
    return toast_response(_("Payment retry started and customer notified"), type="success")


@require_permission("billing.edit")
def payments_view(request, invoice_id):
    """Payment ledger of an invoice + form to record a (partial) payment."""
    invoice = Invoice.objects.for_org(request.organization).filter(id=invoice_id).first()
    if invoice is None:
        raise Http404

    if request.method != "POST":
        form = PaymentForm(initial={"amount": invoice.balance, "method": "bank_transfer"})
        return _payments_modal(request, invoice, form)

    form = PaymentForm(request.POST)
    if form.is_valid():
        paid_on = form.cleaned_data["paid_at"]
        paid_at = (
            timezone.make_aware(timezone.datetime.combine(paid_on, timezone.datetime.min.time()))
            if paid_on else None
        )
        try:
            record_payment(
                invoice, form.cleaned_data["amount"], user=request.user,
                method=form.cleaned_data["method"], reference=form.cleaned_data["reference"],
                paid_at=paid_at,
            )
        except PaymentError as exc:
            form.add_error(None, _(str(exc)))
        else:
            return toast_response(_("Payment recorded successfully"), type="success")
    else:
        log_invalid_payment(invoice, request.user, form)
    return _payments_modal(request, invoice, form)


def log_invalid_payment(invoice, user, form):
    """Rejected-before-service input (e.g. zero/negative amount) is still an attempt."""
    from billing.audit import A, log_invoice
    log_invoice(invoice, A.FAILED, user, attempted="payment",
                error=str(form.errors.as_json()), requested_amount=form.data.get("amount"))


@require_http_methods(["POST"])
@require_permission("billing.edit")
def reverse_payment_view(request, payment_id):
    payment = Payment.objects.filter(
        organization=request.organization, id=payment_id
    ).select_related("invoice").first()
    if payment is None:
        raise Http404
    try:
        reverse_payment(payment, user=request.user, reason=request.POST.get("reason") or request.headers.get("HX-Prompt", ""))
    except PaymentError as exc:
        return toast_response(_(str(exc)), type="error", close_modal=False)
    return toast_response(_("Payment reversed"), type="success")


@require_permission("billing.credit")
def credit_note_view(request, invoice_id):
    """Credit (partially or fully) an invoice. Invoices are never deleted."""
    invoice = Invoice.objects.for_org(request.organization).filter(id=invoice_id).first()
    if invoice is None:
        return permission_denied_response(request, "billing.credit")

    form = CreditNoteForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            create_credit_note(
                invoice, reason=form.cleaned_data["reason"],
                amount=form.cleaned_data["amount"], user=request.user,
            )
        except PaymentError as exc:
            form.add_error(None, _(str(exc)))
        else:
            return toast_response(_("Credit note issued"), type="success")
    return render(request, "billing/credit_note_modal.html", {"form": form, "invoice": invoice})


def _refund_result(refund):
    if refund.status == "succeeded":
        return toast_response(_("Refund sent to the gateway"), type="success")
    return toast_response(_("Refund failed; you can retry it"), type="error")


@require_permission("billing.credit")
def refund_view(request, note_id):
    """Refund (part of) a credit note to the customer's card via the gateway."""
    note = CreditNote.objects.filter(organization=request.organization, id=note_id).select_related(
        "invoice").first()
    if note is None:
        return permission_denied_response(request, "billing.credit")
    pays = [(p, refunds.max_refundable(note, p)) for p in refunds.refundable_payments(note)]
    error = None
    if request.method == "POST":
        pay = next((p for p, _m in pays if str(p.pk) == request.POST.get("payment")), None)
        if pay is None:
            error = _("This payment cannot be refunded online")
        else:
            try:
                refund = refunds.request_refund(
                    note, pay, request.POST.get("amount") or None,
                    idempotency_key=request.POST.get("idempotency_key", "")[:64], user=request.user)
            except PaymentError as exc:
                error = _(str(exc))
            else:
                return _refund_result(refund)
    import uuid
    return render(request, "billing/refund_modal.html", {
        "note": note, "pays": pays, "error": error,
        "idempotency_key": request.POST.get("idempotency_key") or uuid.uuid4().hex,
    })


@require_http_methods(["POST"])
@require_permission("billing.credit")
def retry_refund_view(request, refund_id):
    refund = Refund.objects.filter(organization=request.organization, id=refund_id).first()
    if refund is None:
        raise Http404
    try:
        refund = refunds.retry_refund(refund, user=request.user)
    except PaymentError as exc:
        return toast_response(_(str(exc)), type="error", close_modal=False)
    return _refund_result(refund)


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


def _client_ip(request):
    return request.META.get("REMOTE_ADDR")


def _send_view(request, document):
    from django.utils import translation
    lang = request.POST.get("language") or translation.get_language() or "ar"
    try:
        send_document(
            document, user=request.user, base_url=request.build_absolute_uri("/"),
            language=lang[:2], ip=_client_ip(request),
        )
    except ShareError:
        return toast_response(_("Could not send the document by email"), type="error", close_modal=False)
    return toast_response(_("Document sent to the customer by email"), type="success", close_modal=False)


@require_http_methods(["POST"])
@require_permission("billing.edit")
def send_invoice_view(request, invoice_id):
    invoice = Invoice.objects.for_org(request.organization).filter(id=invoice_id).select_related(
        "organization", "subscription__customer").first()
    if invoice is None:
        return permission_denied_response(request, "billing.edit")
    return _send_view(request, invoice)


@require_http_methods(["POST"])
@require_permission("billing.edit")
def send_credit_note_view(request, note_id):
    note = CreditNote.objects.filter(organization=request.organization, id=note_id).select_related(
        "organization", "invoice__subscription__customer").first()
    if note is None:
        return permission_denied_response(request, "billing.edit")
    return _send_view(request, note)


@require_http_methods(["GET"])
def shared_document(request, token):
    """Public, login-free, read-only view of exactly the document the token names."""
    resolved = resolve_token(token)
    if resolved is None:
        raise Http404
    kind, doc = resolved
    if kind == KIND_INVOICE:
        response = render(request, "billing/invoice_print.html", {
            "invoice": doc, "org": doc.organization, "qr_svg": zatca_qr_svg(doc),
            "can_pay": payments.can_pay_online(doc) and bool(settings.MOYASAR_SECRET_KEY),
            "pay_url": reverse("billing:shared_pay", args=[token]),
            "pay_error": request.GET.get("pay") == "error",
            "pay_currency": settings.PAYMENTS_CURRENCY,
            "pay_confirming": request.GET.get("pay") == "return" and doc.status != "paid"})
    else:
        response = render(request, "billing/credit_note_print.html", {
            "note": doc, "invoice": doc.invoice, "org": doc.organization,
            "type_code": ZATCA_CREDIT_NOTE_TYPE_CODE, "qr_svg": zatca_qr_svg(doc)})
    response["Cache-Control"] = "private, no-store"
    response["Referrer-Policy"] = "no-referrer"
    response["X-Robots-Tag"] = "noindex"
    return response


def _xml_response(doc, filename):
    record = generate_document(doc)  # legacy documents get their record on first download
    resp = HttpResponse(record.xml, content_type="application/xml; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="{filename}.xml"'
    return resp


@require_permission("billing.view")
def invoice_xml(request, invoice_id):
    invoice = get_object_or_404(
        Invoice.objects.for_org(request.organization).select_related(
            "organization", "subscription", "subscription__customer"),
        id=invoice_id,
    )
    return _xml_response(invoice, invoice.display_number)


@require_permission("billing.view")
def credit_note_xml(request, note_id):
    note = get_object_or_404(
        CreditNote.objects.filter(organization=request.organization).select_related(
            "organization", "invoice", "invoice__subscription", "invoice__subscription__customer"),
        id=note_id,
    )
    return _xml_response(note, note.display_number)


def _pdf_response(data, number):
    resp = HttpResponse(data, content_type="application/pdf")
    resp["Content-Disposition"] = f'attachment; filename="{number}.pdf"'
    resp["Cache-Control"] = "private, no-store"
    return resp


@require_permission("billing.view")
def invoice_pdf_view(request, invoice_id):
    invoice = get_object_or_404(
        Invoice.objects.for_org(request.organization).select_related(
            "organization", "subscription", "subscription__customer", "subscription__plan"),
        id=invoice_id,
    )
    log_invoice(invoice, ActivityLog.Action.EXPORTED, request.user, format="pdf")
    return _pdf_response(pdf.invoice_pdf(invoice), invoice.display_number)


@require_permission("billing.view")
def credit_note_pdf_view(request, note_id):
    note = get_object_or_404(
        CreditNote.objects.filter(organization=request.organization).select_related(
            "organization", "invoice", "invoice__subscription", "invoice__subscription__customer"),
        id=note_id,
    )
    log_credit_note_pdf(note, request.user)
    return _pdf_response(pdf.credit_note_pdf(note), note.display_number)


@require_http_methods(["GET"])
def portal_invoice_pdf(request, token, invoice_id):
    customer, ip, limited = _portal_guard(request, token)
    if limited:
        return limited
    doc = get_object_or_404(
        Invoice.objects.filter(organization_id=customer.organization_id, subscription__customer=customer)
        .select_related("organization", "subscription__customer", "subscription__plan"), pk=invoice_id)
    log_invoice(doc, ActivityLog.Action.EXPORTED, None, format="pdf", via="portal")
    return _pdf_response(pdf.invoice_pdf(doc), doc.display_number)


@require_http_methods(["GET"])
def portal_credit_note_pdf(request, token, note_id):
    customer, ip, limited = _portal_guard(request, token)
    if limited:
        return limited
    note = get_object_or_404(
        CreditNote.objects.filter(organization_id=customer.organization_id, invoice__subscription__customer=customer)
        .select_related("organization", "invoice__subscription__customer"), pk=note_id)
    log_credit_note_pdf(note, None, via="portal")
    return _pdf_response(pdf.credit_note_pdf(note), note.display_number)


@require_http_methods(["POST"])
def shared_pay(request, token):
    """Public "Pay now": start a hosted checkout for the invoice the signed link names."""
    resolved = resolve_token(token)
    if resolved is None or resolved[0] != KIND_INVOICE:
        raise Http404
    invoice = resolved[1]
    page = request.build_absolute_uri(reverse("billing:shared_document", args=[token]))
    try:
        attempt = payments.initiate_payment(
            invoice, return_url=page + "?pay=return",
            callback_url=request.build_absolute_uri(reverse("billing:payment_webhook", args=["moyasar"])),
        )
    except payments.PaymentsError:
        return HttpResponseRedirect(page + "?pay=error")
    return HttpResponseRedirect(attempt.checkout_url)


@csrf_exempt
@require_http_methods(["POST"])
def payment_webhook(request, provider):
    """Provider -> us. Authenticated by the provider signature only (no session/CSRF)."""
    cls = payments.PROVIDERS.get(provider)
    if cls is None:
        raise Http404
    try:
        outcome = payments.handle_webhook(cls(), request.headers, request.body)
    except payments.InvalidWebhook as exc:
        logger.warning("Invalid %s webhook rejected: %s (ip=%s)", provider, exc,
                       request.META.get("REMOTE_ADDR"))
        return JsonResponse({"error": "invalid webhook"}, status=400)
    return JsonResponse({"outcome": outcome}, status=400 if outcome == "rejected" else 200)


# ---------------------------------------------------------------- customer portal

def _portal_guard(request, token):
    """Resolve the portal token or raise 404 / return a 429 response. Never leaks data."""
    ip = throttle_client_ip(request)
    if portal.rate_limited(ip):
        return None, None, HttpResponse(status=429, headers={"Retry-After": str(portal.RATE_WINDOW)})
    resolved = portal.resolve_token(token)
    if resolved is None:
        raise Http404
    return resolved[1], ip, None


def _portal_response(response):
    response["Cache-Control"] = "private, no-store"
    response["Referrer-Policy"] = "no-referrer"
    response["X-Robots-Tag"] = "noindex"
    return response


@require_http_methods(["GET"])
def portal_home(request, token):
    customer, ip, limited = _portal_guard(request, token)
    if limited:
        return limited
    portal.log_view(customer, ip, request.path)
    data = portal.portal_data(customer)
    for inv in data["invoices"]:
        inv.portal_url = reverse("billing:portal_invoice", args=[token, inv.pk])
    for note in data["credit_notes"]:
        note.portal_url = reverse("billing:portal_credit_note", args=[token, note.pk])
    card = cards.default_method(customer)
    return _portal_response(render(request, "billing/portal.html", {
        "health": payment_health(customer),
        "customer": customer, "org": customer.organization,
        "plan_result": request.GET.get("plan"), "card_result": request.GET.get("card"),
        "card": card,
        "card_remove_url": reverse("billing:portal_method_remove", args=[token, card.pk]) if card else "",
        "card_add_url": reverse("billing:portal_method_add", args=[token]),
        "moyasar_key": settings.MOYASAR_PUBLISHABLE_KEY, "moyasar_api": settings.MOYASAR_API_URL,
        "pause_result": request.GET.get("pause"),
        "pausable": portal.pause_options(customer, token),
        "subscriptions": portal.plan_change_options(customer, token), **data}))


@require_http_methods(["POST"])
def portal_change_plan(request, token, subscription_id):
    customer, ip, limited = _portal_guard(request, token)
    if limited:
        return limited
    sub = get_object_or_404(
        Subscription.objects.filter(organization_id=customer.organization_id, customer=customer),
        pk=subscription_id)
    home = reverse("billing:portal_home", args=[token])
    plan = Plan.objects.filter(organization_id=customer.organization_id, pk=request.POST.get("plan") or 0).first()
    if plan is None:
        result = "error"
        ActivityLogService.log(
            org_id=customer.organization_id, action=ActivityLog.Action.FAILED,
            entity_type=ActivityLog.EntityType.SUBSCRIPTION, entity_id=sub.id, ip_address=ip,
            metadata={"portal": True, "attempted": "plan_change", "error": "Unknown plan",
                      "client_name": customer.name})
    else:
        try:
            result = request_plan_change(sub, plan, ip=ip)
        except (SubscriptionError, PaymentError):
            result = "error"
    return _portal_response(HttpResponseRedirect(f"{home}?plan={result}"))


def _portal_pause_resume(request, token, subscription_id, action):
    customer, ip, limited = _portal_guard(request, token)
    if limited:
        return limited
    sub = get_object_or_404(
        Subscription.objects.filter(organization_id=customer.organization_id, customer=customer),
        pk=subscription_id)
    try:
        if action == "resume":
            subscription_services.resume_subscription(sub, ip=ip)
            result = "resumed"
        else:
            at_end = request.POST.get("when") == "period_end"
            subscription_services.pause_subscription(sub, at_period_end=at_end, ip=ip)
            result = "scheduled" if at_end else "paused"
    except (SubscriptionError, PaymentError):
        result = "error"
    home = reverse("billing:portal_home", args=[token])
    return _portal_response(HttpResponseRedirect(f"{home}?pause={result}"))


@require_http_methods(["POST"])
def portal_pause(request, token, subscription_id):
    return _portal_pause_resume(request, token, subscription_id, "pause")


@require_http_methods(["POST"])
def portal_resume(request, token, subscription_id):
    return _portal_pause_resume(request, token, subscription_id, "resume")


@require_http_methods(["GET"])
def portal_invoice(request, token, invoice_id):
    customer, ip, limited = _portal_guard(request, token)
    if limited:
        return limited
    doc = get_object_or_404(
        Invoice.objects.filter(organization_id=customer.organization_id, subscription__customer=customer)
        .select_related("organization", "subscription__customer"), pk=invoice_id)
    portal.log_view(customer, ip, request.path)
    return _portal_response(render(request, "billing/invoice_print.html", {
        "invoice": doc, "org": doc.organization, "qr_svg": zatca_qr_svg(doc),
        "can_pay": payments.can_pay_online(doc) and bool(settings.MOYASAR_SECRET_KEY),
        "pay_url": reverse("billing:portal_pay", args=[token, doc.pk]),
        "pay_error": request.GET.get("pay") == "error",
        "pay_currency": settings.PAYMENTS_CURRENCY,
        "pay_confirming": request.GET.get("pay") == "return" and doc.status != "paid",
        "back_url": reverse("billing:portal_home", args=[token]), "portal_token": token}))


@require_http_methods(["GET"])
def portal_credit_note(request, token, note_id):
    customer, ip, limited = _portal_guard(request, token)
    if limited:
        return limited
    note = get_object_or_404(
        CreditNote.objects.filter(organization_id=customer.organization_id, invoice__subscription__customer=customer)
        .select_related("organization", "invoice__subscription__customer"), pk=note_id)
    portal.log_view(customer, ip, request.path)
    return _portal_response(render(request, "billing/credit_note_print.html", {
        "note": note, "invoice": note.invoice, "org": note.organization,
        "type_code": ZATCA_CREDIT_NOTE_TYPE_CODE, "qr_svg": zatca_qr_svg(note),
        "back_url": reverse("billing:portal_home", args=[token]), "portal_token": token}))


@require_http_methods(["POST"])
def portal_pay(request, token, invoice_id):
    customer, ip, limited = _portal_guard(request, token)
    if limited:
        return limited
    invoice = get_object_or_404(
        Invoice.objects.filter(organization_id=customer.organization_id, subscription__customer=customer),
        pk=invoice_id)
    page = request.build_absolute_uri(reverse("billing:portal_invoice", args=[token, invoice.pk]))
    try:
        attempt = payments.initiate_payment(
            invoice, return_url=page,
            callback_url=request.build_absolute_uri(reverse("billing:payment_webhook", args=["moyasar"])))
    except payments.PaymentsError:
        return HttpResponseRedirect(page + "?pay=error")
    return HttpResponseRedirect(attempt.checkout_url)


@require_http_methods(["POST"])
def portal_method_add(request, token):
    customer, ip, limited = _portal_guard(request, token)
    if limited:
        return limited
    try:
        cards.add_method(customer, request.POST.get("token"), ip=ip)
        result = "saved"
    except cards.CardError as exc:
        result = "expired" if "expired" in str(exc) else "error"
    return _portal_response(HttpResponseRedirect(reverse("billing:portal_home", args=[token]) + f"?card={result}"))


@require_http_methods(["POST"])
def portal_method_remove(request, token, method_id):
    customer, ip, limited = _portal_guard(request, token)
    if limited:
        return limited
    try:
        cards.remove_method(customer, method_id, ip=ip)
        result = "removed"
    except cards.CardError:
        result = "error"
    return _portal_response(HttpResponseRedirect(reverse("billing:portal_home", args=[token]) + f"?card={result}"))


@require_http_methods(["POST"])
@require_permission("billing.edit")
def portal_send(request, customer_id):
    from billing.sharing import LANGUAGES, link_max_age_days
    from django.core.mail import send_mail
    from django.template.loader import render_to_string
    from django.utils import translation
    customer = Customer.objects.filter(organization=request.organization, id=customer_id).first()
    if customer is None:
        return permission_denied_response(request, "billing.edit")
    if not (customer.email or "").strip():
        return toast_response(_("Could not send the portal link: the customer has no email"),
                              type="error", close_modal=False)
    lang = (request.POST.get("language") or translation.get_language() or "ar")[:2]
    lang = lang if lang in LANGUAGES else "ar"
    token = portal.issue_link(customer, request.user, ip=_client_ip(request))
    link = request.build_absolute_uri(reverse("billing:portal_home", args=[token]))
    try:
        with translation.override(lang):
            subject = render_to_string("emails/portal_link_subject.txt", {"organization": request.organization}).strip().replace("\n", " ")
            body = render_to_string("emails/portal_link.txt", {
                "customer": customer, "organization": request.organization, "link": link,
                "days": link_max_age_days()})
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [customer.email])
    except Exception:
        logger.exception("Sending portal link failed")
        return toast_response(_("Could not send the portal link"), type="error", close_modal=False)
    return toast_response(_("Portal link sent to the customer by email"), type="success", close_modal=False)


@require_http_methods(["POST"])
@require_permission("billing.edit")
def portal_revoke(request, customer_id):
    customer = Customer.objects.filter(organization=request.organization, id=customer_id).first()
    if customer is None:
        return permission_denied_response(request, "billing.edit")
    if portal.revoke_link(customer, request.user, ip=_client_ip(request)):
        return toast_response(_("Portal link revoked"), type="success", close_modal=False)
    return toast_response(_("No active portal link to revoke"), type="error", close_modal=False)



def _invoice_for_detail(request, invoice_id):
    return get_object_or_404(
        Invoice.objects.for_org(request.organization).select_related(
            "organization", "subscription", "subscription__customer"
        ).prefetch_related("credit_notes", "payments"),
        id=invoice_id,
    )


@require_permission("billing.view")
def invoice_detail(request, invoice_id):
    invoice = _invoice_for_detail(request, invoice_id)
    from activity import audit
    logs = audit.decorate(audit.invoice_trail(request.organization, invoice)[:100])
    return render(request, "billing/detail.html", {
        "invoice": invoice,
        "org": request.organization,
        "customer": invoice.subscription.customer if invoice.subscription_id else None,
        "credit_notes": invoice.credit_notes.prefetch_related("refunds").all(),
        "payments": invoice.payments.all(),
        "reminders": invoice.reminders.filter(organization=request.organization).order_by("-sent_at"),
        "logs": logs,
        "zatca": _zatca_submissions(request, invoice),
        "qr_svg": zatca_qr_svg(invoice),
        "can_credit": invoice.remaining_amount > 0,
        "currency": settings.PAYMENTS_CURRENCY,
    })


def _zatca_submissions(request, invoice):
    """ZATCA status rows (invoice first, then its credit notes), scoped to the tenant."""
    from billing.models import ZatcaSubmission
    rows = []
    for sub in ZatcaSubmission.objects.for_org(request.organization).filter(
            Q(document__invoice=invoice) | Q(document__credit_note__invoice=invoice)
    ).select_related("document__invoice", "document__credit_note").order_by("document__icv"):
        src = sub.document.invoice or sub.document.credit_note
        rows.append({"sub": sub, "number": src.display_number,
                     "is_credit_note": bool(sub.document.credit_note_id)})
    return rows


@require_http_methods(["POST"])
@require_permission("billing.edit")
def zatca_retry_view(request, submission_id):
    from billing.models import ZatcaSubmission
    from billing.zatca_submit import get_client, retry_submission
    sub = ZatcaSubmission.objects.for_org(request.organization).filter(id=submission_id).select_related(
        "document__invoice", "document__credit_note").first()
    if sub is None:
        return permission_denied_response(request, "billing.edit")
    if sub.status in ("reported", "cleared"):
        return toast_response(_("This document was already accepted by ZATCA."), "info")
    if get_client(request.organization) is None:
        return toast_response(_("ZATCA onboarding is not completed for this organization."), "error")
    sub = retry_submission(sub, user=request.user)
    if sub.status in ("reported", "cleared"):
        return toast_response(_("Submitted to ZATCA."), "success")
    return toast_response(_("ZATCA submission failed; it can be retried."), "error")


def _uuid_for(pk):
    import uuid
    return uuid.UUID(int=pk)


@require_http_methods(["POST"])
@require_permission("billing.edit")
def share_link_view(request, invoice_id):
    """Return a signed, expiring read-only link (logged as a share)."""
    from activity.models import ActivityLog
    from activity.services import ActivityLogService
    from billing.sharing import link_max_age_days, make_token
    invoice = Invoice.objects.for_org(request.organization).filter(id=invoice_id).first()
    if invoice is None:
        return permission_denied_response(request, "billing.edit")
    url = request.build_absolute_uri(reverse("billing:shared_document", args=[make_token(KIND_INVOICE, invoice)]))
    ActivityLogService.log(
        org_id=invoice.organization_id, action=ActivityLog.Action.SENT,
        entity_type=ActivityLog.EntityType.INVOICE, entity_id=invoice.pk, user=request.user,
        ip_address=_client_ip(request),
        metadata={"document_number": invoice.display_number, "channel": "link"},
    )
    return JsonResponse({"url": url, "days": link_max_age_days()})


def log_credit_note_pdf(note, user, **extra):
    ActivityLogService.log(
        org_id=note.organization_id, action=ActivityLog.Action.EXPORTED,
        entity_type=ActivityLog.EntityType.CREDIT_NOTE, entity_id=note.pk, user=user,
        metadata={"credit_note_number": note.display_number,
                  "invoice_number": note.invoice.display_number, "format": "pdf", **extra})
