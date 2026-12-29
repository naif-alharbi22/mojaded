"""
Permission catalog for organization-scoped role-based access control.

Permissions are flat string codenames in the form `<feature>.<action>`.
The catalog below is the single source of truth — UI, validation, and
checks should all read from it instead of hard-coding strings.

The organization owner (organization.owner) always passes every check
and never has a Role assigned.
"""

from functools import wraps

from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.utils.translation import gettext as _, gettext_lazy as _l

PERMISSION_GROUPS = [
    {
        "key": "customers",
        "label": _l("Customers"),
        "icon": "users",
        "permissions": [
            ("customers.view",   _l("View customers")),
            ("customers.create", _l("Add customer")),
            ("customers.edit",   _l("Modify customer")),
            ("customers.delete", _l("Delete customer")),
        ],
    },
    {
        "key": "subscriptions",
        "label": _l("Subscriptions"),
        "icon": "credit-card",
        "permissions": [
            ("subscriptions.view",   _l("View subscriptions")),
            ("subscriptions.create", _l("Add subscription")),
            ("subscriptions.edit",   _l("Modify subscription")),
            ("subscriptions.delete", _l("Delete subscription")),
        ],
    },
    {
        "key": "plans",
        "label": _l("Plans"),
        "icon": "box",
        "permissions": [
            ("plans.view",   _l("View plans")),
            ("plans.create", _l("Add plan")),
            ("plans.edit",   _l("Edit plan")),
            ("plans.delete", _l("Delete plan")),
        ],
    },
    {
        "key": "coupons",
        "label": _l("Coupons"),
        "icon": "ticket",
        "permissions": [
            ("coupons.view",   _l("View coupons")),
            ("coupons.create", _l("Add coupon")),
            ("coupons.edit",   _l("Deactivate coupon")),
        ],
    },
    {
        "key": "billing",
        "label": _l("Invoices"),
        "icon": "receipt",
        "permissions": [
            ("billing.view",   _l("View invoices")),
            ("billing.create", _l("Create invoice")),
            ("billing.edit",   _l("Edit invoice")),
            ("billing.credit", _l("Issue credit note / cancel invoice")),
        ],
    },
    {
        "key": "users",
        "label": _l("User accounts"),
        "icon": "user-cog",
        "permissions": [
            ("users.view",   _l("View users")),
            ("users.create", _l("Add user")),
            ("users.edit",   _l("Edit user")),
            ("users.delete", _l("Delete user")),
        ],
    },
    {
        "key": "settings",
        "label": _l("Settings"),
        "icon": "settings",
        "permissions": [
            ("settings.view", _l("View settings")),
            ("settings.edit", _l("Edit settings")),
        ],
    },
]


ALL_PERMISSIONS = [code for group in PERMISSION_GROUPS for code, _ in group["permissions"]]

PERMISSION_LABELS = {
    code: label for group in PERMISSION_GROUPS for code, label in group["permissions"]
}


SYSTEM_ROLES = [
    {
        "slug": "owner",
        "name": "مالك",
        "description": "صلاحيات كاملة بما فيها إدارة الفريق والملاك الآخرين",
        "permissions": list(ALL_PERMISSIONS),
    },
    {
        "slug": "admin",
        "name": "مسؤول",
        "description": "صلاحيات كاملة عدا حذف المنشأة",
        "permissions": list(ALL_PERMISSIONS),
    },
    {
        "slug": "manager",
        "name": "محرر بيانات",
        "description": "إدخال وتعديل البيانات دون إدارة المستخدمين أو الإعدادات",
        "permissions": [
            "customers.view", "customers.create", "customers.edit",
            "subscriptions.view", "subscriptions.create", "subscriptions.edit",
            "plans.view", "plans.create", "plans.edit",
            "coupons.view", "coupons.create", "coupons.edit",
            "billing.view", "billing.create", "billing.edit",
            "settings.view",
        ],
    },
    {
        "slug": "accountant",
        "name": "محاسب",
        "description": "اطلاع على الفواتير والتقارير وإصدار إشعارات دائنة دون تعديل الإعدادات",
        "permissions": [
            "customers.view",
            "subscriptions.view",
            "plans.view",
            "coupons.view",
            "billing.view",
            "billing.credit",
        ],
    },
    {
        "slug": "viewer",
        "name": "مشاهد",
        "description": "اطلاع فقط على البيانات دون أي تعديل",
        "permissions": [
            "customers.view",
            "subscriptions.view",
            "plans.view",
            "coupons.view",
            "billing.view",
            "settings.view",
        ],
    },
]


def is_organization_owner(user):
    org = getattr(user, "organization", None)
    if not org:
        return False
    return org.owner_id == user.id


def has_permission(user, codename):
    """Return True if user has the given permission.

    The organization owner always returns True. Other users must have a role
    whose permissions list contains the codename. Unknown codenames return
    False (fail closed).
    """
    if not user or not user.is_authenticated:
        return False
    if codename not in PERMISSION_LABELS:
        return False
    if is_organization_owner(user):
        return True
    role = getattr(user, "role", None)
    if role is None:
        return False
    return codename in (role.permissions or [])


def _is_htmx(request):
    return request.headers.get("HX-Request") == "true"


def permission_denied_response(request, codename=None, message=None):
    """Build the appropriate "no permission" response for the request.

    HTMX requests get a modal (rendered as an OOB swap into
    `#permission-modal-mount`) plus a toast, with `HX-Reswap: none`
    so the originally-targeted element is left untouched. Regular page
    requests are redirected to the dedicated access-denied page.
    """
    label = PERMISSION_LABELS.get(codename, "") if codename else ""
    context = {
        "permission": codename,
        "permission_label": label,
        "message": message or _("You do not have permission to perform this action"),
    }

    if _is_htmx(request):
        modal_html = render_to_string(
            "components/_no_permission_modal.html", context, request=request
        )
        toast_html = render_to_string(
            "components/toast.html",
            {
                "type": "error",
                "message": context["message"],
                "language": "ar",
                "close_modal": False,
            },
            request=request,
        )
        response = HttpResponse(modal_html + toast_html, status=200)
        response["HX-Reswap"] = "none"
        return response

    return render(request, "access_denied.html", context, status=403)


def require_permission(codename):
    """View decorator that gates a view behind a permission codename.

    Usage:
        @require_permission("customers.create")
        def new_customer(request): ...
    """
    def decorator(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            if not has_permission(request.user, codename):
                return permission_denied_response(request, codename)
            return view(request, *args, **kwargs)
        return wrapper
    return decorator


def require_any_permission(*codenames):
    """View decorator: allow if the user holds ANY of the given codenames."""
    def decorator(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            if not any(has_permission(request.user, c) for c in codenames):
                return permission_denied_response(request, codenames[0] if codenames else None)
            return view(request, *args, **kwargs)
        return wrapper
    return decorator


# Display names for the built-in roles (stored in Arabic in the database).
SYSTEM_ROLE_DISPLAY = {
    "owner": (_l("Owner"), _l("Full access including managing the team and other owners")),
    "accountant": (_l("Accountant"), _l("View invoices and reports and issue credit notes; no settings access")),
    "admin": (_l("Administrator"), _l("Full permissions except deleting the organization")),
    "manager": (_l("Data editor"), _l("Enter and edit data without managing users or settings")),
    "viewer": (_l("Viewer"), _l("View-only access to data, no editing")),
}


def is_owner_level(user):
    """Primary organization owner or a member holding the system `owner` role."""
    if is_organization_owner(user):
        return True
    role = getattr(user, "role", None)
    return bool(role and role.is_system and role.slug == "owner")


def is_admin_level(user):
    """Owner-level users plus members holding the system `admin` role."""
    if not user or not user.is_authenticated:
        return False
    if is_owner_level(user):
        return True
    role = getattr(user, "role", None)
    return bool(role and role.is_system and role.slug == "admin")


def require_admin_level(view):
    """View decorator: organization owner / owner role / admin role only (MOJ-133)."""
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not is_admin_level(request.user):
            return permission_denied_response(request, None)
        return view(request, *args, **kwargs)
    return wrapper
