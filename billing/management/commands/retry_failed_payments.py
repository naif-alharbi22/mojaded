from django.core.management.base import BaseCommand

from billing.retries import run_payment_retries


class Command(BaseCommand):
    help = "Start due failed-payment retries and apply past_due/unpaid/cancelled transitions (idempotent)."

    def handle(self, *args, **options):
        result = run_payment_retries()
        self.stdout.write(self.style.SUCCESS(f"Payment retries completed: {result}"))
