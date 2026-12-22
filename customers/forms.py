# customers/forms.py

from django import forms
from django.utils.translation import gettext as _
from .models import Customer


class CustomerForm(forms.ModelForm):
    class Meta:
        model = Customer
        fields = ["name", "email", "phone", "vat_number", "vat_treatment", "vat_exemption_reason", "street", "building_number",
                  "city", "postal_code", "country", "language"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["vat_treatment"].required = False
        self.fields["language"].required = False

    def clean_vat_treatment(self):
        return self.cleaned_data.get("vat_treatment") or "standard"

    def clean_country(self):
        return (self.cleaned_data.get("country") or "SA").strip().upper()

    def clean(self):
        data = super().clean()
        if data.get("vat_treatment", "standard") != "standard" and not (data.get("vat_exemption_reason") or "").strip():
            self.add_error("vat_exemption_reason", _("A reason is required for zero-rated or exempt customers"))
        if data.get("vat_number"):
            for f in ("street", "building_number", "city", "postal_code"):
                if not data.get(f):
                    self.add_error(f, _("Required when a VAT number is set"))
        return data
