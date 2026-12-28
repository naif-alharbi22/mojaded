import zoneinfo
from django.shortcuts import redirect
from django.urls import reverse
from django.conf import settings
from django.utils import timezone



DEFAULT_TIMEZONE = "Asia/Riyadh"


class TenantMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.user.is_authenticated:
            request.organization = getattr(request.user, "organization", None)
        else:
            request.organization = None
        return self.get_response(request)


class OrganizationAccessMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):

        if request.user.is_authenticated:
            organization = getattr(request.user, "organization", None)

            if organization and organization.status != "active":

                allowed_paths = [
                    reverse("subscriptions:account_inactive"),
                    reverse("logout"),
                ]

                if request.path not in allowed_paths:
                    return redirect("subscriptions:account_inactive")

        return self.get_response(request)

class PlatformAccessMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path

        if (
            path.startswith(settings.STATIC_URL)
            or path.startswith(settings.MEDIA_URL)
            or path.startswith("/admin/")
            or path == "/favicon.ico"
            or path == "/healthz/"
            or path.startswith("/invite/")  # single-use token protected in its view
            or path.startswith("/billing/portal/")  # signed-token protected in its view
            or path.startswith("/billing/share/")  # signed-token protected in its view
            or path.startswith("/billing/webhooks/")  # provider-signature protected in its view
            or path == "/internal/run-renewals/"  # bearer-token protected in its view
            or path == "/internal/run-webhooks/"  # bearer-token protected in its view
            or path.startswith("/api/v1/")  # API-key protected in its views
        ):
            return self.get_response(request)

        public_paths = {
            reverse("landing"),
            reverse("login"),
            reverse("two_factor_challenge"),
            reverse("register"),
            reverse("forgot_password"),
            reverse("verify_code"),
            reverse("reset_password"),
            reverse("subscriptions:account_inactive"),
        }

        is_app_area = path not in public_paths

        if is_app_area:
            if not request.user.is_authenticated:
                return redirect(f"{reverse('login')}?next={path}")

            organization = getattr(request.user, "organization", None)
            if organization and organization.status != "active":
                return redirect("subscriptions:account_inactive")

        return self.get_response(request)
    

class OrganizationTimezoneMiddleware:
    """Activate the current organization's time zone (default Asia/Riyadh)."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        org = getattr(user, "organization", None) if user is not None else None
        name = getattr(org, "timezone", None) or DEFAULT_TIMEZONE
        try:
            timezone.activate(zoneinfo.ZoneInfo(name))
        except (zoneinfo.ZoneInfoNotFoundError, ValueError):
            timezone.activate(zoneinfo.ZoneInfo(DEFAULT_TIMEZONE))
        try:
            return self.get_response(request)
        finally:
            timezone.deactivate()


class TwoFactorMiddleware:
    """Tracks login sessions (so revoked ones are listed) and forces admins of
    organizations that require 2FA to enroll before using the app."""

    EXEMPT_PREFIXES = ("/security/", "/i18n/", "/healthz/")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = request.user
        if user.is_authenticated:
            from accounts import twofactor
            twofactor.touch_session(request)
            path = request.path
            if (
                not path.startswith(self.EXEMPT_PREFIXES)
                and not path.startswith(settings.STATIC_URL)
                and not path.startswith(settings.MEDIA_URL)
                and path != reverse("logout")
                and twofactor.must_enroll(user)
            ):
                return redirect("security")
        return self.get_response(request)
