from django.utils.translation import gettext as _, gettext_lazy as _l
import secrets
import string

from django.db.models import Count
from django.http import Http404, HttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from accounts import team, twofactor
from accounts.models import Invitation
from accounts.models import Role, User
from organizations.models import Organization
from accounts.permissions import (
    is_owner_level,
    PERMISSION_GROUPS,
    PERMISSION_LABELS,
    has_permission,
    is_organization_owner,
    permission_denied_response,
    require_permission,
)
from common.toast_utils import toast_response
from setting.forms import DunningSettingsForm, EditUserForm, NewUserForm, OrganizationForm, RoleForm, SubscriptionStatusForm
from subscriptions.models import SubscriptionStatus
from django.db.models import Q


# ---------- helpers ----------

def _generate_password(length=12):
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _users_qs(organization):
    return User.objects.filter(organization=organization).select_related("role").order_by(
        "-id"
    )


def _pending_invites(organization):
    return [i for i in Invitation.objects.filter(organization=organization,
                                                 accepted_at__isnull=True, revoked_at__isnull=True)
            .select_related("role") if i.is_pending]


def _assignable_roles(organization, actor):
    roles = Role.objects.filter(organization=organization)
    if not is_owner_level(actor):
        roles = roles.exclude(slug="owner", is_system=True)
    return roles


def _roles_qs(organization):
    return (
        Role.objects.filter(organization=organization)
        .annotate(user_count=Count("users"))
        .order_by("-is_system", "name")
    )


def _statuses_qs(organization):
    return (
        SubscriptionStatus.objects
        .filter(Q(organization=organization) | Q(organization__isnull=True))
        .order_by("-is_default", "name")
    )


# ---------- main settings page ----------

@require_permission("settings.view")
def view_settings(request):
    org = request.user.organization

    if request.method == "POST":
        if not has_permission(request.user, "settings.edit"):
            return permission_denied_response(request, "settings.edit")
        form = OrganizationForm(request.POST, instance=org)
        if form.is_valid():
            old_2fa = Organization.objects.values_list("require_2fa_for_admins", flat=True).get(pk=org.pk)
            form.save()
            if old_2fa != org.require_2fa_for_admins:
                twofactor.log_event(request.user, "org_2fa_requirement_changed", request,
                                    old=old_2fa, new=org.require_2fa_for_admins)
            return toast_response(_("Settings updated successfully"), type="success", close_modal=False)
        if request.headers.get("HX-Request"):
            # Show the validation errors in place instead of swapping nothing.
            response = render(request, "setting/_org_form.html", {"form": form, "organization": org})
            response["HX-Retarget"] = "#org-form"
            response["HX-Reswap"] = "outerHTML"
            return response
    else:
        form = OrganizationForm(instance=org)

    # Make sure system roles exist for orgs that pre-date this feature.
    Role.ensure_system_roles(org)

    users = _users_qs(org)
    roles = _roles_qs(org)
    subscription_statuses = _statuses_qs(org)

    from billing.models import DunningSettings
    dunning_row = DunningSettings.objects.filter(organization=org).first() or DunningSettings(organization=org)
    return render(request, "setting/index.html", {
        "dunning_form": DunningSettingsForm(instance=dunning_row),
        **_zatca_ctx(org),
        "form": form,
        "organization": org,
        "users": users,
        "invitations": _pending_invites(org),
        "can_manage_team": has_permission(request.user, "users.create"),
        "roles": roles,
        "permission_groups": PERMISSION_GROUPS,
        "subscription_statuses": subscription_statuses,
    })


@require_permission("settings.edit")
@require_http_methods(["POST"])
def dunning_settings(request):
    from billing.models import DunningSettings
    org = request.organization
    row = DunningSettings.objects.filter(organization=org).first() or DunningSettings(organization=org)
    keys = ("enabled", "schedule", "max_attempts", "retry_enabled", "retry_schedule",
            "grace_days", "final_action")
    before = {k: getattr(row, k) for k in keys}
    form = DunningSettingsForm(request.POST, instance=row)
    if not form.is_valid():
        response = render(request, "setting/_dunning_form.html", {"dunning_form": form})
        response["HX-Retarget"] = "#dunning-form"
        response["HX-Reswap"] = "outerHTML"
        return response
    row = form.save(commit=False)
    row.organization = org
    row.save()
    from activity.models import ActivityLog
    from activity.services import ActivityLogService
    ActivityLogService.log(
        org_id=org.pk, action=ActivityLog.Action.UPDATED, entity_type=ActivityLog.EntityType.REPORT,
        entity_id=org.pk, user=request.user,
        metadata={"setting": "dunning", "before": before,
                  "after": {k: getattr(row, k) for k in keys}},
    )
    return toast_response(_("Dunning settings saved"), type="success", close_modal=False)


# ---------- ZATCA onboarding ----------

def _zatca_ctx(org):
    from billing import zatca_onboarding as zo
    cred = zo.get_credential(org)
    return {"zatca": cred, "zatca_expiry": zo.expiry_state(cred)}


@require_permission("settings.edit")
@require_http_methods(["POST"])
def zatca_step(request, step):
    """One onboarding step: environment | csr | compliance | check | production."""
    from billing import zatca_onboarding as zo
    org = request.organization
    try:
        if step == "environment":
            zo.set_environment(org, request.POST.get("environment", ""), user=request.user)
        elif step == "csr":
            zo.generate_csr(org, user=request.user)
        elif step == "compliance":
            zo.request_compliance_csid(org, request.POST.get("otp", ""), user=request.user)
        elif step == "check":
            zo.run_compliance_check(org, user=request.user)
        elif step == "production":
            zo.request_production_csid(org, user=request.user)
        else:
            raise Http404
    except zo.OnboardingError as exc:
        response = render(request, "setting/_zatca_card.html", {**_zatca_ctx(org), "zatca_error": str(exc)})
        response["HX-Retarget"] = "#zatca-card"
        response["HX-Reswap"] = "outerHTML"
        return response
    response = render(request, "setting/_zatca_card.html", {**_zatca_ctx(org), "zatca_ok": True})
    response["HX-Retarget"] = "#zatca-card"
    response["HX-Reswap"] = "outerHTML"
    return response


# ---------- users ----------

@require_permission("users.view")
def users_list(request):
    org = request.organization
    users = _users_qs(org)
    return render(request, "setting/_users_table.html", {
        "users": users,
        "organization": org,
        "invitations": _pending_invites(org),
        "can_manage_team": has_permission(request.user, "users.create"),
    })


@require_permission("users.create")
def new_user(request):
    org = request.organization

    if request.method == "POST":
        form = NewUserForm(request.POST, organization=org)
        if form.is_valid():
            password = _generate_password()
            user = User.objects.create_user(
                username=form.cleaned_data["username"],
                email=form.cleaned_data["email"],
                password=password,
                first_name=form.cleaned_data.get("first_name", ""),
                last_name=form.cleaned_data.get("last_name", ""),
            )
            user.organization = org
            user.role = form.cleaned_data.get("role")
            user.save()
            return render(request, "setting/_password_modal.html", {
                "created_user": user,
                "password": password,
            })
    else:
        form = NewUserForm(organization=org)

    return render(request, "setting/_user_modal.html", {
        "form": form,
        "organization": org,
    })


@require_permission("users.edit")
def edit_user(request, user_id):
    org = request.organization
    target = User.objects.filter(id=user_id, organization=org).first()
    if target is None:
        return permission_denied_response(request, "users.edit")

    is_owner = is_organization_owner(target)

    if request.method == "POST":
        form = EditUserForm(request.POST, organization=org, user=target)
        if form.is_valid():
            target.first_name = form.cleaned_data.get("first_name", "")
            target.last_name = form.cleaned_data.get("last_name", "")
            new_role = form.cleaned_data.get("role")
            if not is_owner:
                if new_role is not None and new_role.id != target.role_id:
                    try:
                        team.change_role(org, request.user, target.id, new_role)
                    except team.TeamError as exc:
                        return toast_response(str(exc), type="error")
                    target.refresh_from_db()
                target.is_active = form.cleaned_data.get("is_active", True)
            target.save(update_fields=["first_name", "last_name", "is_active"])
            return toast_response(_("User updated successfully"), type="success", name_trigger="usersChanged")
    else:
        form = EditUserForm(
            organization=org,
            user=target,
            initial={
                "first_name": target.first_name,
                "last_name": target.last_name,
                "role": target.role_id,
                "is_active": target.is_active,
            },
        )

    return render(request, "setting/_user_modal.html", {
        "form": form,
        "organization": org,
        "target_user": target,
        "is_owner": is_owner,
    })


@require_http_methods(["DELETE", "POST"])
@require_permission("users.delete")
def delete_user(request, user_id):
    org = request.organization
    target = User.objects.filter(id=user_id, organization=org).first()
    if target is None:
        return permission_denied_response(request, "users.delete")

    if is_organization_owner(target):
        return toast_response(_("The organization owner cannot be deleted"), type="error")
    if target.id == request.user.id:
        return toast_response(_("You cannot delete your own account"), type="error")

    try:
        team.remove_member(org, request.user, target.id)
    except team.TeamError as exc:
        return toast_response(str(exc), type="error")
    return toast_response(_("User removed from the team"), type="success", name_trigger="usersChanged")


# ---------- roles ----------

@require_permission("settings.view")
def roles_list(request):
    org = request.organization
    roles = _roles_qs(org)
    return render(request, "setting/_roles_grid.html", {
        "roles": roles,
    })


@require_permission("settings.edit")
def new_role(request):
    org = request.organization

    if request.method == "POST":
        form = RoleForm(request.POST, organization=org)
        if form.is_valid():
            form.save()
            return toast_response(_("Role created successfully"), type="success", name_trigger="rolesChanged")
    else:
        form = RoleForm(organization=org)

    return render(request, "setting/_role_modal.html", {
        "form": form,
        "permission_groups": PERMISSION_GROUPS,
        "selected_permissions": set(form["permissions"].value() or []),
    })


@require_permission("settings.edit")
def edit_role(request, role_id):
    org = request.organization
    role = Role.objects.filter(id=role_id, organization=org).first()
    if role is None:
        return permission_denied_response(request, "settings.edit")

    if request.method == "POST":
        form = RoleForm(request.POST, instance=role, organization=org)
        if form.is_valid():
            form.save()
            return toast_response(_("Role updated successfully"), type="success", name_trigger="rolesChanged")
    else:
        form = RoleForm(instance=role, organization=org)

    selected = set(form["permissions"].value() or role.permissions or [])

    return render(request, "setting/_role_modal.html", {
        "form": form,
        "role": role,
        "permission_groups": PERMISSION_GROUPS,
        "selected_permissions": selected,
    })


@require_http_methods(["DELETE", "POST"])
@require_permission("settings.edit")
def delete_role(request, role_id):
    org = request.organization
    role = Role.objects.filter(id=role_id, organization=org).first()
    if role is None:
        return permission_denied_response(request, "settings.edit")
    if role.is_system:
        return toast_response(_("A system role cannot be deleted"), type="error")
    if role.users.exists():
        return toast_response(_("This role is in use — move its users first"), type="error")

    role.delete()
    return toast_response(_("Role deleted successfully"), type="success", name_trigger="rolesChanged")


# ---------- subscription statuses ----------

@require_permission("settings.view")
def statuses_list(request):
    org = request.organization
    statuses = _statuses_qs(org)
    return render(request, "setting/_statuses_table.html", {
        "subscription_statuses": statuses,
    })


@require_permission("settings.edit")
def new_status(request):
    org = request.organization

    if request.method == "POST":
        form = SubscriptionStatusForm(request.POST, organization=org)
        if form.is_valid():
            form.save()
            return toast_response(_("Status created successfully"), type="success", name_trigger="statusesChanged")
    else:
        form = SubscriptionStatusForm(organization=org)

    return render(request, "setting/_status_modal.html", {
        "form": form,
    })


@require_permission("settings.edit")
def edit_status(request, status_id):
    org = request.organization
    status = SubscriptionStatus.objects.filter(id=status_id, organization=org).first()
    if status is None:
        return permission_denied_response(request, "settings.edit")

    if request.method == "POST":
        form = SubscriptionStatusForm(request.POST, instance=status, organization=org)
        if form.is_valid():
            form.save()
            return toast_response(_("Status updated successfully"), type="success", name_trigger="statusesChanged")
    else:
        form = SubscriptionStatusForm(instance=status, organization=org)

    return render(request, "setting/_status_modal.html", {
        "form": form,
        "status": status,
    })


@require_http_methods(["DELETE", "POST"])
@require_permission("settings.edit")
def delete_status(request, status_id):
    org = request.organization
    status = SubscriptionStatus.objects.filter(id=status_id, organization=org).first()
    if status is None:
        return permission_denied_response(request, "settings.edit")
    if status.subscription_set.exists():
        return toast_response(_("This status is in use — move its subscriptions first"), type="error")

    status.delete()
    return toast_response(_("Status deleted successfully"), type="success", name_trigger="statusesChanged")



# ---------- team invitations (MOJ-129) ----------

@require_http_methods(["GET", "POST"])
@require_permission("users.create")
def invite_member(request):
    org = request.organization
    Role.ensure_system_roles(org)
    roles = _assignable_roles(org, request.user)
    error = None
    if request.method == "POST":
        role = roles.filter(pk=request.POST.get("role") or 0).first()
        if role is None:
            error = _("Choose a role")
        else:
            try:
                team.invite(org, request.user, request.POST.get("email", ""), role,
                            request.POST.get("language", "ar"))
            except team.TeamError as exc:
                error = _("This person is already a member") if exc.code == "member" else (
                    _("Enter a valid email") if exc.code == "email" else _("You cannot grant this role"))
            else:
                return toast_response(_("Invitation sent"), type="success", name_trigger="usersChanged")
    return render(request, "setting/_invite_modal.html", {
        "roles": roles, "error": error, "organization": org,
        "email": request.POST.get("email", ""),
    })


@require_http_methods(["POST"])
@require_permission("users.delete")
def revoke_invitation(request, invitation_id):
    try:
        team.revoke_invite(request.organization, request.user, invitation_id)
    except team.TeamError:
        return permission_denied_response(request, "users.delete")
    return toast_response(_("Invitation revoked"), type="success", name_trigger="usersChanged")
