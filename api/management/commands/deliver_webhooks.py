from django.core.management.base import BaseCommand

from api.webhooks import deliver_due


class Command(BaseCommand):
    help = "Attempt every pending webhook delivery that is due (retries with backoff)."

    def handle(self, *args, **options):
        self.stdout.write(str(deliver_due()))
