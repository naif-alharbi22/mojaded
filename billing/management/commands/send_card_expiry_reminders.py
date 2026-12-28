from django.core.management.base import BaseCommand

from billing.card_expiry import run_card_expiry_reminders


class Command(BaseCommand):
    help = "Email customers whose saved card expires within 30/7 days (once per threshold)."

    def handle(self, *args, **options):
        self.stdout.write(self.style.SUCCESS(f"Card expiry reminders: {run_card_expiry_reminders()}"))
