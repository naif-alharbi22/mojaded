from django.core.management.base import BaseCommand

from billing.renewals import run_renewals


class Command(BaseCommand):
    help = "Create renewal invoices and mark late invoices overdue (idempotent)."

    def handle(self, *args, **options):
        result = run_renewals()
        self.stdout.write(self.style.SUCCESS(f"Renewal job completed: {result}"))
