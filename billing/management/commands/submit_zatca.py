from django.core.management.base import BaseCommand

from billing.zatca_submit import get_client, process_due


class Command(BaseCommand):
    help = "Submit pending invoices/credit notes to ZATCA and retry failed ones with backoff."

    def handle(self, *args, **options):
        if get_client() is None:
            self.stdout.write("ZATCA credentials not configured; submissions stay pending.")
            return
        self.stdout.write(self.style.SUCCESS(f"ZATCA submission: {process_due()}"))
