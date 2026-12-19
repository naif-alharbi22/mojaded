from django.db import migrations


def backfill(apps, schema_editor):
    """Make the plan the single source of price and cycle.

    Subscriptions without a plan, or whose own amount/cycle differ from their
    plan, get a dedicated plan carrying the values they were billed with.
    """
    Subscription = apps.get_model("subscriptions", "Subscription")
    Plan = apps.get_model("subscriptions", "Plan")
    for sub in Subscription.objects.select_related("plan").iterator():
        plan = sub.plan
        if plan is not None and plan.amount == sub.amount and plan.billing_cycle == sub.subscription_type:
            continue
        name = f"Legacy {sub.subscription_type} {sub.amount}"
        sub.plan = Plan.objects.filter(
            organization_id=sub.organization_id, name=name,
            amount=sub.amount, billing_cycle=sub.subscription_type,
        ).first() or Plan.objects.create(
            organization_id=sub.organization_id, name=name,
            amount=sub.amount, billing_cycle=sub.subscription_type,
            description="Created by migration from a subscription-level price.",
        )
        sub.save(update_fields=["plan"])


class Migration(migrations.Migration):
    dependencies = [("subscriptions", "0008_status_per_org_constraints")]
    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
