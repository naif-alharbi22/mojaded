import pytest

from activity.models import ActivityLog
from activity.services import ActivityLogService
from common.testing import make_org, make_subscription

pytestmark = pytest.mark.django_db


def test_subscription_shortcuts_do_not_crash_and_use_customer():
    org, owner = make_org()
    sub = make_subscription(org)
    ActivityLogService.subscription_created(org.id, sub, owner)
    ActivityLogService.subscription_renewed(org.id, sub, owner, old_end_date="2026-01-01")
    ActivityLogService.subscription_expired(org.id, sub)
    ActivityLogService.subscription_updated(org.id, sub, owner, {"amount": {"old": "1", "new": "2"}})
    logs = ActivityLog.objects.filter(org_id=org.id)
    assert logs.count() == 4
    assert all(l.metadata["client_name"] == "Cust" for l in logs)


def test_created_log_records_plan_name_and_value():
    org, owner = make_org()
    sub = make_subscription(org)
    ActivityLogService.subscription_created(org.id, sub, owner)
    meta = ActivityLog.objects.get().metadata
    assert meta["plan_name"] == sub.plan.name and meta["value"] == str(sub.amount)
