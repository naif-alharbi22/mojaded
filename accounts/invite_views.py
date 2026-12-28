"""Public invitation acceptance flow (MOJ-129)."""
from django.contrib.auth import login, password_validation
from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from accounts import team
from accounts.models import User


@require_http_methods(["GET", "POST"])
def accept_invite(request, token):
    inv = team.get_pending(token)
    if inv is None:
        return render(request, "accounts/accept_invite.html", {"invalid": True}, status=404)
    existing = User.objects.filter(email__iexact=inv.email).first()
    ctx = {"invitation": inv, "organization": inv.organization, "role": inv.role,
           "existing": existing, "errors": []}
    authed = request.user.is_authenticated
    if request.method == "GET":
        return render(request, "accounts/accept_invite.html", ctx)

    if authed:
        user = request.user
    elif existing:
        ctx["errors"].append(_("An account with this email already exists. Log in first, then open the link again."))
        return render(request, "accounts/accept_invite.html", ctx, status=400)
    else:
        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")
        errors = []
        if not username:
            errors.append(_("Username is required"))
        elif User.objects.filter(username__iexact=username).exists():
            errors.append(_("Username is already taken"))
        if password != request.POST.get("password2", ""):
            errors.append(_("Passwords do not match"))
        try:
            password_validation.validate_password(password, User(username=username, email=inv.email))
        except ValidationError as exc:
            errors.extend(exc.messages)
        if errors:
            ctx["errors"] = errors
            ctx["username"] = username
            return render(request, "accounts/accept_invite.html", ctx, status=400)
        user = None

    try:
        with transaction.atomic():
            if user is None:
                user = User.objects.create_user(username=username, email=inv.email, password=password)
            team.accept(token, user)
    except team.TeamError as exc:
        ctx["errors"] = [_("This invitation cannot be accepted with this account.") if exc.code != "invalid"
                         else _("This invitation is invalid or has expired.")]
        return render(request, "accounts/accept_invite.html", ctx, status=400)
    if not authed:
        login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    return redirect("dashboard:dashboard")
