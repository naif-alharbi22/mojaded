from django.core.management.base import BaseCommand

from billing.cards import run_auto_charges
from billing.renewals import run_renewals


class Command(BaseCommand):
    help = "Create renewal invoices and mark late invoices overdue (idempotent)."

    def handle(self, *args, **options):
        result = run_renewals()
        self.stdout.write(self.style.SUCCESS(f"Renewal job completed: {result}"))
        charges = run_auto_charges()
        self.stdout.write(self.style.SUCCESS(f"Automatic card charges: {charges}"))
