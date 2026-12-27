from django.core.management.base import BaseCommand, CommandError

from organizations.models import Organization
from billing import zatca_onboarding as zo


class Command(BaseCommand):
    help = "Onboard an organization to ZATCA: --step csr|compliance|check|production."

    def add_arguments(self, parser):
        parser.add_argument("org_slug")
        parser.add_argument("--step", required=True, choices=["csr", "compliance", "check", "production"])
        parser.add_argument("--otp", default="", help="6-digit OTP from the Fatoora portal (compliance step)")
        parser.add_argument("--environment", choices=["sandbox", "production"])

    def handle(self, *args, **o):
        try:
            org = Organization.objects.get(slug=o["org_slug"])
        except Organization.DoesNotExist:
            raise CommandError("Unknown organization")
        try:
            if o["environment"]:
                zo.set_environment(org, o["environment"])
            step = o["step"]
            if step == "csr":
                zo.generate_csr(org)
            elif step == "compliance":
                zo.request_compliance_csid(org, o["otp"])
            elif step == "check":
                zo.run_compliance_check(org)
            else:
                zo.request_production_csid(org)
        except zo.OnboardingError as exc:
            raise CommandError(str(exc))
        cred = zo.get_credential(org)
        self.stdout.write(self.style.SUCCESS(f"{org.slug}: {cred.environment} / {cred.status}"))
