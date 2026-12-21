from django.utils import translation

from activity.models import ActivityLog
from billing.models import Invoice


def _label(choices, value):
    return str(dict(choices)[value])


def test_activity_and_status_labels_follow_language():
    with translation.override("en"):
        assert _label(ActivityLog.Action.choices, "issued") == "Issued"
        assert _label(ActivityLog.Action.choices, "credited") == "Credit note"
        assert _label(Invoice.STATUS_CHOICES, "pending") == "Pending"
    with translation.override("ar"):
        assert _label(ActivityLog.Action.choices, "issued") == "أُصدرت"
        assert _label(Invoice.STATUS_CHOICES, "pending") == "قيد الانتظار"
        assert _label(Invoice.STATUS_CHOICES, "paid") == "مدفوعة"
