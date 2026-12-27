from django.core.management.base import BaseCommand

from billing.zatca_onboarding import expiry_state
from billing.zatca_submit import process_due
from billing.models import ZatcaCredential


class Command(BaseCommand):
    help = ("Submit pending invoices/credit notes to ZATCA (each organization with its own "
            "credentials; others are skipped) and retry failed ones with backoff.")

    def handle(self, *args, **options):
        for cred in ZatcaCredential.objects.select_related("organization"):
            state = expiry_state(cred)
            if state:
                self.stderr.write(f"WARNING: ZATCA credential for {cred.organization.slug} is {state} "
                                  f"({cred.expires_at:%Y-%m-%d}); renew it.")
        self.stdout.write(self.style.SUCCESS(f"ZATCA submission: {process_due()}"))
