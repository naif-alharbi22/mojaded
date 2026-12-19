from decimal import Decimal

from django import forms
from .models import Invoice, Payment
from subscriptions.models import Subscription


class InvoiceForm(forms.ModelForm):
    class Meta:
        model = Invoice
        fields = ["subscription", "invoice_type", "subtotal", "issue_date", "due_date"]
        widgets = {
            "issue_date": forms.DateInput(attrs={"type": "date"}),
            "due_date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, organization=None, **kwargs):
        super().__init__(*args, **kwargs)
        if organization:
            self.fields["subscription"].queryset = Subscription.objects.for_org(organization)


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
