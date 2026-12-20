# customers/forms.py

from django import forms
from django.utils.translation import gettext as _
from .models import Customer


class CustomerForm(forms.ModelForm):
    class Meta:
        model = Customer
        fields = ["name", "email", "phone", "vat_number", "street", "building_number",
                  "city", "postal_code", "country"]

    def clean_country(self):
        return (self.cleaned_data.get("country") or "SA").strip().upper()

    def clean(self):
        data = super().clean()
        if data.get("vat_number"):
            for f in ("street", "building_number", "city", "postal_code"):
                if not data.get(f):
                    self.add_error(f, _("Required when a VAT number is set"))
        return data
