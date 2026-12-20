from django.contrib import messages
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from accounts import twofactor
from accounts.models import RecoveryCode, UserSession


def _render(request, **extra):
    user = request.user
    key = request.session.session_key
    ctx = {
        "has_2fa": twofactor.has_2fa(user),
        "must_enroll": twofactor.must_enroll(user),
        "recovery_remaining": RecoveryCode.objects.filter(user=user, used_at__isnull=True).count(),
        "sessions": UserSession.objects.filter(user=user),
        "current_session_key": key,
    }
    ctx.update(extra)
    return render(request, "accounts/security.html", ctx)


def security_view(request):
    secret = None if twofactor.has_2fa(request.user) else twofactor.pending_secret(request.user)
    extra = {}
    if secret:
        uri = twofactor.provisioning_uri(request.user, secret)
        extra = {"pending_secret": secret, "qr_svg": twofactor.qr_svg(uri)}
    return _render(request, **extra)


@require_POST
def enroll_start(request):
    if not twofactor.has_2fa(request.user):
        twofactor.begin_enrollment(request.user)
    return redirect("security")


@require_POST
def enroll_confirm(request):
    codes = twofactor.confirm_enrollment(request.user, request.POST.get("code", ""), request)
    if codes is None:
        messages.error(request, _("Invalid verification code"))
        return redirect("security")
    return _render(request, recovery_codes=codes)


@require_POST
def disable(request):
    result = twofactor.disable_2fa(
        request.user, request.POST.get("password", ""), request.POST.get("code", ""), request
    )
    if result == "ok":
        messages.success(request, _("Two-factor authentication disabled"))
    elif result == "blocked":
        messages.error(request, _("Too many attempts, please try again later"))
    else:
        messages.error(request, _("Incorrect password or verification code"))
    return redirect("security")


@require_POST
def session_revoke(request, session_id):
    if twofactor.revoke_session(request.user, session_id, request):
        messages.success(request, _("Session revoked"))
    return redirect("security")


@require_POST
def sessions_revoke_others(request):
    count = twofactor.revoke_other_sessions(request.user, request)
    messages.success(request, _("Signed out %(count)d other session(s)") % {"count": count})
    return redirect("security")
