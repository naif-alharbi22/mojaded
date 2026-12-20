from django.utils.translation import gettext as _, gettext_lazy as _l
from django.shortcuts import render, redirect
from django.contrib.auth import authenticate, login, logout
from django.contrib import messages
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.text import slugify
from django.db import transaction
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.utils import timezone
from django.conf import settings
import logging
import os

from accounts.models import User, PasswordResetCode
from accounts import throttle, twofactor
from django.contrib.auth import password_validation
from django.core.exceptions import ValidationError
from organizations.models import Organization

logger = logging.getLogger(__name__)

LOGIN_LIMIT, LOGIN_WINDOW = 5, 15 * 60
FORGOT_LIMIT, FORGOT_WINDOW = 5, 60 * 60
VERIFY_LIMIT, VERIFY_WINDOW = 10, 15 * 60
THROTTLED_MSG = _l("Too many attempts, please try again later")


def landing_page(request):
    return render(request, "landing.html")

def login_view(request):
    if request.user.is_authenticated:
        return redirect("dashboard:dashboard")

    next_url = request.GET.get("next") or request.POST.get("next")

    if request.method == "POST":
        username = request.POST.get("username")
        password = request.POST.get("password")

        ip = throttle.client_ip(request)
        pair_key = f"login:{ip}:{(username or '').lower()[:60]}"
        ip_key = f"login-ip:{ip}"
        if (throttle.is_blocked(pair_key, LOGIN_LIMIT, LOGIN_WINDOW)
                or throttle.is_blocked(ip_key, LOGIN_LIMIT * 4, LOGIN_WINDOW)):
            messages.error(request, THROTTLED_MSG)
            return render(request, "login.html", {"next": next_url}, status=429)

        user = authenticate(request, username=username, password=password)

        if user is None:
            throttle.record_failure(pair_key, LOGIN_WINDOW)
            throttle.record_failure(ip_key, LOGIN_WINDOW)
            messages.error(request, _("Incorrect username or password"))
            return render(request, "login.html", {"next": next_url})

        organization = getattr(user, "organization", None)
        if organization and organization.status != "active":
            messages.error(request, _("Your organization's account is not active"))
            return redirect("subscriptions:account_inactive")

        throttle.reset(pair_key)

        if twofactor.has_2fa(user):
            request.session.flush()  # never carry an unauthenticated session across
            request.session["2fa_user_id"] = user.pk
            request.session["2fa_backend"] = user.backend
            request.session["2fa_started"] = timezone.now().timestamp()
            request.session["2fa_next"] = next_url or ""
            return redirect("two_factor_challenge")

        login(request, user)

        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            return redirect(next_url)

        return redirect("dashboard:dashboard")

    return render(request, "login.html", {"next": next_url})

TWOFA_PENDING_TTL = 10 * 60


def two_factor_challenge_view(request):
    if request.user.is_authenticated:
        return redirect("dashboard:dashboard")
    user_id = request.session.get("2fa_user_id")
    started = request.session.get("2fa_started", 0)
    user = User.objects.filter(pk=user_id).first() if user_id else None
    if user is None or timezone.now().timestamp() - started > TWOFA_PENDING_TTL:
        request.session.flush()
        return redirect("login")

    if request.method == "POST":
        ok, blocked = twofactor.verify_challenge(user, request.POST.get("code", ""), request)
        if blocked:
            messages.error(request, THROTTLED_MSG)
            return render(request, "two_factor_challenge.html", status=429)
        if not ok:
            messages.error(request, _("Invalid verification code"))
            return render(request, "two_factor_challenge.html")
        next_url = request.session.get("2fa_next", "")
        backend = request.session.get("2fa_backend")
        request.session.flush()
        user.backend = backend
        login(request, user, backend=backend)
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            return redirect(next_url)
        return redirect("dashboard:dashboard")

    return render(request, "two_factor_challenge.html")


def _password_errors(password, user=None):
    try:
        password_validation.validate_password(password, user)
    except ValidationError as exc:
        return list(exc.messages)
    return []


def register_view(request):
    if request.user.is_authenticated:
        return redirect("dashboard:dashboard")

    if request.method == "POST":
        org_name = request.POST.get("org_name", "").strip()
        username = request.POST.get("username", "").strip()
        email = request.POST.get("email", "").strip()
        password = request.POST.get("password", "")
        password2 = request.POST.get("password2", "")

        errors = []

        if not org_name:
            errors.append(_("Organization name is required"))
        if not username:
            errors.append(_("Username is required"))
        if not email:
            errors.append(_("Email is required"))
        if not password:
            errors.append(_("Password is required"))
        if password != password2:
            errors.append(_("Passwords do not match"))
        if password:
            errors.extend(_password_errors(password, User(username=username, email=email)))
        if User.objects.filter(username=username).exists():
            errors.append(_("Username is already taken"))
        if User.objects.filter(email=email).exists():
            errors.append(_("Email is already in use"))

        if errors:
            for error in errors:
                messages.error(request, error)
            return render(request, "register.html", {
                "org_name": org_name,
                "username": username,
                "email": email,
            })

        # Create org + user in a transaction
        with transaction.atomic():
            # Generate unique slug
            base_slug = slugify(org_name, allow_unicode=True) or "org"
            slug = base_slug
            counter = 1
            while Organization.objects.filter(slug=slug).exists():
                slug = f"{base_slug}-{counter}"
                counter += 1

            user = User.objects.create_user(
                username=username,
                email=email,
                password=password,
            )

            org = Organization.objects.create(
                name=org_name,
                slug=slug,
                owner=user,
                status="active",
            )

            user.organization = org
            user.save()

        login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        return redirect("dashboard:dashboard")

    return render(request, "register.html")


def forgot_password_view(request):
    if request.user.is_authenticated:
        return redirect("dashboard:dashboard")

    if request.method == "POST":
        email = request.POST.get("email", "").strip()

        if not email:
            messages.error(request, _("Email is required"))
            return render(request, "forgot_password.html")

        ip_key = f"forgot-ip:{throttle.client_ip(request)}"
        if throttle.is_blocked(ip_key, FORGOT_LIMIT, FORGOT_WINDOW):
            messages.error(request, THROTTLED_MSG)
            return render(request, "forgot_password.html", status=429)
        throttle.record_failure(ip_key, FORGOT_WINDOW)

        # Don't reveal whether the email exists — always behave the same
        user = User.objects.filter(email=email).first()
        if user:
            # Throttle: don't allow more than 1 code per 60 seconds
            recent = PasswordResetCode.objects.filter(
                user=user,
                created_at__gte=timezone.now() - timezone.timedelta(seconds=60),
            ).exists()

            if not recent:
                _obj, plain_code = PasswordResetCode.create_for_user(user)
                try:
                    send_reset_code_email(user, plain_code)
                except Exception:
                    # Never surface delivery failures: they would reveal that the account exists.
                    logger.exception("Failed to send password reset email (user id=%s)", user.pk)

        # Stash the email in session so the verify page can use it
        request.session["password_reset_email"] = email
        messages.success(
            request,
            _("If the email is registered with us, a verification code has been sent to it.")
        )
        return redirect("verify_code")

    return render(request, "forgot_password.html")


def verify_code_view(request):
    if request.user.is_authenticated:
        return redirect("dashboard:dashboard")

    email = request.session.get("password_reset_email")
    if not email:
        return redirect("forgot_password")

    if request.method == "POST":
        code = request.POST.get("code", "").strip()

        if not code or len(code) != 6:
            messages.error(request, _("Incorrect code"))
            return render(request, "verify_code.html", {"email": email})

        ip_key = f"verify-ip:{throttle.client_ip(request)}"
        email_key = f"verify:{email.lower()[:100]}"
        if (throttle.is_blocked(ip_key, VERIFY_LIMIT, VERIFY_WINDOW)
                or throttle.is_blocked(email_key, PasswordResetCode.MAX_ATTEMPTS, VERIFY_WINDOW)):
            messages.error(request, THROTTLED_MSG)
            return render(request, "verify_code.html", {"email": email}, status=429)

        user = User.objects.filter(email=email).first()
        reset_code = None
        if user:
            with transaction.atomic():
                candidate = (
                    PasswordResetCode.objects.select_for_update()
                    .filter(user=user, used=False)
                    .order_by("-created_at").first()
                )
                if candidate and candidate.is_valid():
                    if candidate.matches(code):
                        reset_code = candidate
                    else:
                        candidate.attempts += 1
                        if candidate.attempts >= PasswordResetCode.MAX_ATTEMPTS:
                            candidate.used = True
                        candidate.save(update_fields=["attempts", "used"])

        if not reset_code:
            throttle.record_failure(email_key, VERIFY_WINDOW)
            throttle.record_failure(ip_key, VERIFY_WINDOW)
            messages.error(request, _("Incorrect or expired code"))
            return render(request, "verify_code.html", {"email": email})

        # Mark code as verified — store the reset_code id in session for the next step
        request.session["password_reset_code_id"] = reset_code.id
        return redirect("reset_password")

    return render(request, "verify_code.html", {"email": email})


def reset_password_view(request):
    #TODO : add meddile to check if code is valid and not expired, if not redirect to forgot password with error message
    if request.user.is_authenticated:
        return redirect("dashboard:dashboard")

    # understand which user is resetting password based on the code id stored in session from the previous step
    code_id = request.session.get("password_reset_code_id")
    if not code_id:
        return redirect("forgot_password")

    reset_code = PasswordResetCode.objects.filter(id=code_id, used=False).first()
    if not reset_code or not reset_code.is_valid():
        messages.error(request, _("Session expired, please try again"))
        request.session.pop("password_reset_code_id", None)
        request.session.pop("password_reset_email", None)
        return redirect("forgot_password")

    if request.method == "POST":
        password = request.POST.get("password", "")
        password2 = request.POST.get("password2", "")

        errors = []
        errors.extend(_password_errors(password, reset_code.user))
        if password != password2:
            errors.append(_("Passwords do not match"))

        if errors:
            for e in errors:
                messages.error(request, e)
            return render(request, "reset_password.html")

        with transaction.atomic():
            user = reset_code.user
            user.set_password(password)
            user.save()

            reset_code.used = True
            reset_code.save()

        request.session.pop("password_reset_code_id", None)
        request.session.pop("password_reset_email", None)

        messages.success(request, _("Password changed successfully, you can now log in"))
        return redirect("login")

    return render(request, "reset_password.html")


def send_reset_code_email(user, code):
    subject = _("Password reset code — Mujaddid")
    context = {"user": user, "code": code, "ttl_minutes": 10}

    text_body = render_to_string("emails/password_reset.txt", context)
    html_body = render_to_string("emails/password_reset.html", context)

    send_mail(
        subject=subject,
        message=text_body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[user.email],
        html_message=html_body,
        fail_silently=False,
    )


def logout_view(request):
    logout(request)
    return redirect("landing")

def healthz(request):
    """Liveness + real DB round trip. Exposes only the vendor, never secrets."""
    from django.db import connection
    from django.http import JsonResponse
    vendor = connection.vendor
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
    except Exception:
        logger.exception("healthz: database unreachable")
        return JsonResponse({"status": "error", "database": "unreachable", "vendor": vendor}, status=503)
    if not settings.DEBUG and vendor != "postgresql" and os.environ.get("ALLOW_SQLITE", "").lower() not in ("1", "true"):
        return JsonResponse({"status": "error", "database": "ok", "vendor": vendor,
                             "detail": "PostgreSQL required in production"}, status=503)
    return JsonResponse({"status": "ok", "database": "ok", "vendor": vendor})
