from django import forms
from django.db.models import Q

from .models import Plan, Subscription, SubscriptionStatus
from customers.models import Customer


class NewSubscriptionForm(forms.ModelForm):
    class Meta:
        model = Subscription
        fields = [
            "customer",
            "plan",
            "start_date",
            "duration_months",
            "status",
            "note",
        ]

        widgets = {
            "start_date": forms.DateInput(attrs={"type": "date"}),
            "note": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, organization=None, **kwargs):
        super().__init__(*args, **kwargs)
        if organization:
            self.fields["customer"].queryset = Customer.objects.for_org(organization)
            self.fields["plan"].queryset = Plan.objects.for_org(organization)
            self.fields["status"].queryset = SubscriptionStatus.objects.filter(
                Q(organization=organization) | Q(organization__isnull=True)
            )


class PlanForm(forms.ModelForm):
    class Meta:
        model = Plan
        fields = ["name", "description", "amount", "billing_cycle", "trial_days"]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 3}),
        }
