from decimal import Decimal

from django import forms
from django.utils.translation import gettext as _
from .models import Invoice, Payment
from subscriptions.models import Subscription


class InvoiceForm(forms.ModelForm):
    class Meta:
        model = Invoice
        fields = ["subscription", "invoice_type", "subtotal", "vat_treatment", "vat_exemption_reason", "issue_date", "due_date"]
        widgets = {
            "issue_date": forms.DateInput(attrs={"type": "date"}),
            "due_date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, organization=None, **kwargs):
        super().__init__(*args, **kwargs)
        if organization:
            self.fields["subscription"].queryset = Subscription.objects.for_org(organization)
        self.fields["vat_exemption_reason"].required = False
        self.fields["vat_treatment"].required = False

    def clean_vat_treatment(self):
        return self.cleaned_data.get("vat_treatment") or "standard"

    def clean(self):
        data = super().clean()
        if data.get("vat_treatment", "standard") != "standard" and not (data.get("vat_exemption_reason") or "").strip():
            self.add_error("vat_exemption_reason", _("A reason is required for zero-rated or exempt invoices"))
        if data.get("invoice_type") == "subscription" and not data.get("subscription"):
            self.add_error("subscription", _("Select a subscription for a subscription invoice"))
        return data


class CreditNoteForm(forms.Form):
    reason = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}))
    amount = forms.DecimalField(
        required=False, min_value=Decimal("0.01"), max_digits=10, decimal_places=2,
        help_text="Leave empty to credit the full remaining amount",
    )


class PaymentForm(forms.Form):
    amount = forms.DecimalField(min_value=Decimal("0.01"), max_digits=10, decimal_places=2)
    method = forms.ChoiceField(choices=Payment.METHOD_CHOICES)
    reference = forms.CharField(required=False, max_length=100)
    paid_at = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
