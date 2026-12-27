from django.utils.translation import gettext as _, gettext_lazy as _l
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.shortcuts import render
from django.db.models import Q
from django.views.decorators.http import require_http_methods

from accounts.permissions import permission_denied_response, require_permission
from common.toast_utils import toast_response
from customers.forms import CustomerForm
from customers import privacy
from customers.models import Customer


@require_permission("customers.view")
def customers_view(request):
    customers = Customer.objects.for_org(request.organization)

    search_query = request.GET.get("search", "")
    if search_query:
        customers = customers.filter(
            Q(name__icontains=search_query) |
            Q(email__icontains=search_query) |
            Q(phone__icontains=search_query)
        )

    context = {
        "customers": customers,
        "search": search_query,
        "can_privacy": privacy.can_manage_privacy(request.user),
    }

    if request.headers.get("HX-Request"):
        return render(request, "customers/index.html#content", context)

    return render(request, "customers/index.html", context)


@require_permission("customers.create")
def new_customer(request):
    if request.method == "POST":
        form = CustomerForm(request.POST)
        if form.is_valid():
            customer = form.save(commit=False)
            customer.organization = request.organization
            customer.save()
            return toast_response(_("Customer created successfully"), type="success")
    else:
        form = CustomerForm()

    return render(request, "customers/modal.html", {"form": form})


@require_permission("customers.edit")
def edit_customer(request, customer_id):
    customer = Customer.objects.for_org(request.organization).filter(id=customer_id).first()
    if customer is None:
        return permission_denied_response(request, "customers.edit")

    if request.method == "POST":
        form = CustomerForm(request.POST, instance=customer)
        if form.is_valid():
            form.save()
            return toast_response(_("Customer updated successfully"), type="success")
    else:
        form = CustomerForm(instance=customer)

    return render(request, "customers/modal.html", {"form": form})


@require_http_methods(["DELETE"])
@require_permission("customers.delete")
def delete_customer(request, customer_id):
    customer = Customer.objects.for_org(request.organization).filter(id=customer_id).first()
    if customer is None:
        return permission_denied_response(request, "customers.delete")
    customer.delete()
    return toast_response(_("Customer deleted successfully"), type="success")


def _privacy_customer(request, customer_id):
    if not privacy.can_manage_privacy(request.user):
        return None
    return Customer.objects.for_org(request.organization).filter(id=customer_id).first()


def export_customer_data(request, customer_id):
    """PDPL access request: download everything held about the customer (admin only)."""
    customer = _privacy_customer(request, customer_id)
    if customer is None:
        return HttpResponse(status=404)
    data = privacy.export_customer(customer, user=request.user, ip=request.META.get("REMOTE_ADDR"))
    if request.GET.get("format") == "csv":
        body, ctype, ext = privacy.export_csv(data), "text/csv; charset=utf-8", "csv"
    else:
        body, ctype, ext = privacy.export_json(data), "application/json", "json"
    response = HttpResponse(body, content_type=ctype)
    response["Content-Disposition"] = f'attachment; filename="customer-{customer.pk}-data.{ext}"'
    return response


@require_http_methods(["POST"])
def anonymise_customer_data(request, customer_id):
    """PDPL erasure request: anonymise PII, keep fiscal documents (admin only)."""
    customer = _privacy_customer(request, customer_id)
    if customer is None:
        return HttpResponse(status=404)
    try:
        privacy.anonymise_customer(customer, user=request.user, ip=request.META.get("REMOTE_ADDR"))
    except privacy.PrivacyError as exc:
        return toast_response(_(str(exc)), type="error", close_modal=False)
    return toast_response(_("Customer anonymised. Issued invoices and credit notes were kept."),
                          type="success")
