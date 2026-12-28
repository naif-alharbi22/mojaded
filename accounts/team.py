"""Team membership service (MOJ-129): invite, accept, change role, remove.

Views call these functions; they enforce tenant scoping, the owner rules and write the
activity log (actor, org, before/after). Invoices stay immutable whatever the role.
"""
import secrets
from datetime import timedelta

from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from accounts.models import Invitation, Role, User
from accounts.permissions import is_organization_owner, is_owner_level
from activity.models import ActivityLog
from activity.services import ActivityLogService


class TeamError(Exception):
    """Business-rule violation; `code` is stable for views/tests."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _log(org, actor, action, entity_type, pk, meta):
    import uuid
    return ActivityLogService.log(org_id=uuid.UUID(int=org.pk) if isinstance(org.pk, int) else org.pk,
                                  action=action, entity_type=entity_type,
                                  entity_id=uuid.UUID(int=pk), user=actor, metadata=meta)


def _role_label(role):
    return role.slug if role else None


def _check_can_assign(actor, role):
    if role.slug == "owner" and role.is_system and not is_owner_level(actor):
        raise TeamError("owner_only", "Only an owner can grant the owner role")


def invite(org, actor, email, role, language="ar"):
    email = (email or "").strip().lower()
    if not email:
        raise TeamError("email", "Email is required")
    if role.organization_id != org.id:
        raise TeamError("role", "Unknown role")
    _check_can_assign(actor, role)
    if User.objects.filter(organization=org, email__iexact=email).exists():
        raise TeamError("member", "Already a member")
    token = secrets.token_urlsafe(32)
    with transaction.atomic():
        Invitation.objects.filter(organization=org, email__iexact=email, accepted_at__isnull=True,
                                  revoked_at__isnull=True).update(revoked_at=timezone.now())
        inv = Invitation.objects.create(
            organization=org, email=email, role=role,
            language=language if language in ("ar", "en") else "ar",
            token_hash=Invitation.hash_token(token), invited_by=actor,
            expires_at=timezone.now() + timedelta(days=Invitation.TTL_DAYS))
        _log(org, actor, ActivityLog.Action.INVITED, ActivityLog.EntityType.INVITATION, inv.pk,
             {"email": email, "role": {"old": None, "new": role.slug}})
    url = settings.SITE_URL + reverse("accept_invite", args=[token])
    ctx = {"organization": org, "role": role, "url": url, "lang": inv.language,
           "days": Invitation.TTL_DAYS, "inviter": actor}
    subject = render_to_string("emails/team_invite_subject.txt", ctx).strip().replace("\n", " ")
    send_mail(subject, render_to_string("emails/team_invite.txt", ctx),
              settings.DEFAULT_FROM_EMAIL, [email])
    return inv, token


def get_pending(token):
    inv = (Invitation.objects.select_related("organization", "role")
           .filter(token_hash=Invitation.hash_token(token or "")).first())
    return inv if inv and inv.is_pending else None


def accept(token, user):
    """Join `user` (already authenticated/created, org-less) to the invited org."""
    with transaction.atomic():
        inv = (Invitation.objects.select_for_update()
               .select_related("organization", "role")
               .filter(token_hash=Invitation.hash_token(token or "")).first())
        if inv is None or not inv.is_pending:
            raise TeamError("invalid", "Invitation is invalid, used or expired")
        if user.organization_id and user.organization_id != inv.organization_id:
            raise TeamError("other_org", "Account already belongs to another organization")
        if (user.email or "").lower() != inv.email.lower():
            raise TeamError("email_mismatch", "Invitation was sent to a different email")
        user.organization = inv.organization
        user.role = inv.role
        user.save(update_fields=["organization", "role"])
        inv.accepted_at = timezone.now()
        inv.accepted_by = user
        inv.save(update_fields=["accepted_at", "accepted_by"])
        _log(inv.organization, user, ActivityLog.Action.INVITE_ACCEPTED,
             ActivityLog.EntityType.USER, user.pk,
             {"email": inv.email, "invitation_id": inv.pk, "role": {"old": None, "new": inv.role.slug}})
    return inv


def revoke_invite(org, actor, invitation_id):
    inv = Invitation.objects.filter(pk=invitation_id, organization=org).first()
    if inv is None:
        raise TeamError("not_found", "Invitation not found")
    if inv.accepted_at is None and inv.revoked_at is None:
        inv.revoked_at = timezone.now()
        inv.save(update_fields=["revoked_at"])
    return inv


def _member(org, user_id):
    target = User.objects.filter(pk=user_id, organization=org).select_related("role").first()
    if target is None:
        raise TeamError("not_found", "Member not found")
    return target


def _owner_count(org):
    co = User.objects.filter(organization=org, role__slug="owner", role__is_system=True,
                             is_active=True).exclude(pk=org.owner_id).count()
    return 1 + co


def change_role(org, actor, user_id, role):
    target = _member(org, user_id)
    if role.organization_id != org.id:
        raise TeamError("role", "Unknown role")
    if is_organization_owner(target):
        raise TeamError("last_owner", "The organization owner cannot be demoted")
    if target.pk == actor.pk:
        raise TeamError("self", "You cannot change your own role")
    if target.role and target.role.slug == "owner" and target.role.is_system and not is_owner_level(actor):
        raise TeamError("owner_only", "Only an owner can change an owner")
    _check_can_assign(actor, role)
    old = _role_label(target.role)
    with transaction.atomic():
        target.role = role
        target.save(update_fields=["role"])
        _log(org, actor, ActivityLog.Action.ROLE_CHANGED, ActivityLog.EntityType.USER, target.pk,
             {"username": target.username, "role": {"old": old, "new": role.slug}})
    return target


def remove_member(org, actor, user_id):
    target = _member(org, user_id)
    if is_organization_owner(target):
        raise TeamError("last_owner", "The organization owner cannot be removed")
    if target.pk == actor.pk:
        raise TeamError("self", "You cannot remove yourself")
    if target.role and target.role.slug == "owner" and target.role.is_system and not is_owner_level(actor):
        raise TeamError("owner_only", "Only an owner can remove an owner")
    old = _role_label(target.role)
    with transaction.atomic():
        target.organization = None
        target.role = None
        target.save(update_fields=["organization", "role"])
        _log(org, actor, ActivityLog.Action.REMOVED, ActivityLog.EntityType.USER, target.pk,
             {"username": target.username, "email": target.email, "role": {"old": old, "new": None}})
    return target
