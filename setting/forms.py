from django.utils.translation import gettext as _, gettext_lazy as _l
from django import forms

from accounts.models import Role, User
from accounts.permissions import ALL_PERMISSIONS
from organizations.models import Organization
from subscriptions.models import SubscriptionStatus


class OrganizationForm(forms.ModelForm):
    class Meta:
        model = Organization
        fields = ["name", "seller_name", "seller_name_ar", "vat_number", "vat_rate", "commercial_registration", "address", "phone", "email", "logo_url", "timezone", "require_2fa_for_admins"]


class DunningSettingsForm(forms.ModelForm):
    class Meta:
        from billing.models import DunningSettings as _D
        model = _D
        fields = ["enabled", "schedule", "max_attempts"]

    def clean_schedule(self):
        from billing.models import DunningSettings
        try:
            offsets = DunningSettings.parse_schedule(self.cleaned_data["schedule"])
        except ValueError:
            raise forms.ValidationError(
                _("Enter whole day offsets separated by commas, e.g. -3,1,7,14 (max 365)."))
        if len(offsets) > 10:
            raise forms.ValidationError(_("At most 10 reminder stages."))
        return ",".join(str(o) for o in offsets)

    def clean_max_attempts(self):
        n = self.cleaned_data["max_attempts"]
        if not 1 <= n <= 10:
            raise forms.ValidationError(_("Max attempts must be between 1 and 10."))
        return n


class NewUserForm(forms.Form):
    username = forms.CharField(max_length=150)
    email = forms.EmailField()
    first_name = forms.CharField(max_length=150, required=False)
    last_name = forms.CharField(max_length=150, required=False)
    role = forms.ModelChoiceField(queryset=Role.objects.none(), required=False)

    def __init__(self, *args, organization=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.organization = organization
        if organization is not None:
            self.fields["role"].queryset = Role.objects.filter(organization=organization)

    def clean_username(self):
        username = self.cleaned_data["username"].strip()
        if User.objects.filter(username__iexact=username).exists():
            raise forms.ValidationError(_("Username is already taken"))
        return username

    def clean_email(self):
        email = self.cleaned_data["email"].strip()
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError(_("Email is already in use"))
        return email


class EditUserForm(forms.Form):
    first_name = forms.CharField(max_length=150, required=False)
    last_name = forms.CharField(max_length=150, required=False)
    role = forms.ModelChoiceField(queryset=Role.objects.none(), required=False)
    is_active = forms.BooleanField(required=False)

    def __init__(self, *args, organization=None, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.organization = organization
        self.user = user
        if organization is not None:
            self.fields["role"].queryset = Role.objects.filter(organization=organization)


class RoleForm(forms.ModelForm):
    permissions = forms.MultipleChoiceField(
        choices=[(p, p) for p in ALL_PERMISSIONS],
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )

    class Meta:
        model = Role
        fields = ["name", "description"]

    def __init__(self, *args, organization=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.organization = organization
        if self.instance and self.instance.pk:
            self.fields["permissions"].initial = self.instance.permissions or []

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        if not name:
            raise forms.ValidationError(_("Name is required"))
        qs = Role.objects.filter(organization=self.organization, name__iexact=name)
        if self.instance and self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError(_("A role with this name already exists"))
        return name

    def save(self, commit=True):
        role = super().save(commit=False)
        role.organization = self.organization
        if not role.slug:
            from django.utils.text import slugify
            base = slugify(role.name, allow_unicode=True) or "role"
            slug = base
            i = 1
            while Role.objects.filter(organization=self.organization, slug=slug).exclude(pk=role.pk).exists():
                slug = f"{base}-{i}"
                i += 1
            role.slug = slug
        role.permissions = self.cleaned_data.get("permissions") or []
        if commit:
            role.save()
        return role


class SubscriptionStatusForm(forms.ModelForm):
    class Meta:
        model = SubscriptionStatus
        fields = ["name", "is_default"]

    def __init__(self, *args, organization=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.organization = organization

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        if not name:
            raise forms.ValidationError(_("Name is required"))
        qs = SubscriptionStatus.objects.filter(
            name__iexact=name, organization=self.organization
        )
        if self.instance and self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError(_("A status with this name already exists"))
        return name

    def save(self, commit=True):
        status = super().save(commit=False)
        status.organization = self.organization
        if commit:
            status.save()
        return status
