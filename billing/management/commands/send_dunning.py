from django.core.management.base import BaseCommand

from billing.dunning import run_dunning


class Command(BaseCommand):
    help = "Send before-due / on-due / overdue invoice reminder emails (idempotent)."

    def handle(self, *args, **options):
        result = run_dunning()
        self.stdout.write(self.style.SUCCESS(f"Dunning completed: {result}"))
