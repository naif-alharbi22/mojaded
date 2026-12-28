from django.db import models
from django.contrib.auth import get_user_model
import uuid

from django.utils.translation import gettext_lazy as _

User = get_user_model()


class ActivityLog(models.Model):

    class Action(models.TextChoices):
        CREATED  = "created",  _("Created")
        UPDATED  = "updated",  _("Updated")
        DELETED  = "deleted",  _("Deleted")
        EXPIRED  = "expired",  _("Expired")
        RENEWED  = "renewed",  _("Renewed")
        CANCELLED = "cancelled", _("Cancelled")
        ISSUED   = "issued",   _("Issued")
        SENT     = "sent",     _("Sent")
        PAID     = "paid",     _("Paid")
        STATUS_CHANGED = "status_changed", _("Status changed")
        CREDITED = "credited", _("Credit note")
        PAYMENT_RECORDED = "payment_recorded", _("Payment recorded")
        PAYMENT_REVERSED = "payment_reversed", _("Payment reversed")
        FAILED   = "failed",   _("Failed attempt")
        REMINDER_SENT = "reminder_sent", _("Reminder sent")
        XML_GENERATED = "xml_generated", _("XML generated")
        REMINDER_FAILED = "reminder_failed", _("Reminder failed")
        PAYMENT_INITIATED = "payment_initiated", _("Online payment started")
        PAYMENT_SUCCEEDED = "payment_succeeded", _("Online payment succeeded")
        PAYMENT_FAILED = "payment_failed", _("Online payment failed")
        REFUND_REQUESTED = "refund_requested", _("Refund requested")
        REFUND_SUCCEEDED = "refund_succeeded", _("Refund succeeded")
        REFUND_FAILED = "refund_failed", _("Refund failed")
        PORTAL_VIEWED = "portal_viewed", _("Customer portal visited")
        PORTAL_REVOKED = "portal_revoked", _("Portal link revoked")
        SECURITY = "security", _("Security event")
        REVOKED = "revoked", _("Key revoked")
        DELIVERED = "delivered", _("Webhook delivery")
        ZATCA_SUBMITTED = "zatca_submitted", _("ZATCA submission attempt")
        EXPORTED = "exported", _("Exported")
        APPLIED = "applied", _("Applied")
        REDEEMED = "redeemed", _("Redeemed")
        DEACTIVATED = "deactivated", _("Deactivated")
        REMOVED = "removed", _("Removed")
        RETRY_ATTEMPTED = "retry_attempted", _("Payment retry attempted")
        METHOD_ADDED = "method_added", _("Payment method added")
        METHOD_REMOVED = "method_removed", _("Payment method removed")
        METHOD_EXPIRED = "method_expired", _("Payment method expired")
        INVITED = "invited", _("Team invitation sent")
        INVITE_ACCEPTED = "invite_accepted", _("Team invitation accepted")
        ROLE_CHANGED = "role_changed", _("Role changed")

    class EntityType(models.TextChoices):
        SUBSCRIPTION = "subscription", _("Subscription")
        CLIENT       = "client",       _("Customer")
        PLAN         = "plan",         _("Plan")
        USER         = "user",         _("User")
        NOTIFICATION = "notification", _("Notification")
        INVOICE      = "invoice",      _("Invoice")
        CREDIT_NOTE  = "credit_note",  _("Credit note")
        API_KEY      = "api_key",      _("API key")
        WEBHOOK_ENDPOINT = "webhook_endpoint", _("Webhook")
        WEBHOOK_DELIVERY = "webhook_delivery", _("Webhook delivery")
        REPORT = "report", _("Report")
        COUPON = "coupon", _("Coupon")
        METERED_ITEM = "metered_item", _("Metered item")
        USAGE_RECORD = "usage_record", _("Usage record")
        INVITATION = "invitation", _("Team invitation")

    id          = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    org_id      = models.UUIDField(db_index=True)
    user        = models.ForeignKey(
                    User,
                    null=True, blank=True,
                    on_delete=models.SET_NULL,
                    related_name="activity_logs",
                    help_text="None لو العملية تلقائية من النظام"
                  )
    entity_type = models.CharField(max_length=50, choices=EntityType.choices, db_index=True)
    entity_id   = models.UUIDField(db_index=True)  # integer pks are stored as UUID(int=pk)
    action      = models.CharField(max_length=20, choices=Action.choices, db_index=True)
    metadata    = models.JSONField(default=dict, blank=True)
    ip_address  = models.GenericIPAddressField(null=True, blank=True)
    created_at  = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "activity_logs"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["org_id", "created_at"]),
            models.Index(fields=["entity_type", "entity_id"]),
            models.Index(fields=["org_id", "entity_type", "action"]),
        ]

    def __str__(self):
        actor = self.user.get_full_name() if self.user else "النظام"
        return f"[{self.get_action_display()}] {self.get_entity_type_display()} {self.entity_id} — {actor}"