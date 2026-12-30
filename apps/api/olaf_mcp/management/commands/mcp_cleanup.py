from django.core.management.base import BaseCommand

from olaf_mcp import cleanup


class Command(BaseCommand):
    help = "Úklid prošlých OAuth tokenů, nepoužívaných MCP klientů, limitů a starého auditu."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true", help="Jen spočítá, co by se smazalo."
        )

    def handle(self, *args, dry_run=False, **options):
        report = cleanup.run(dry_run=dry_run)
        prefix = "Smazalo by se" if dry_run else "Smazáno"
        self.stdout.write(
            f"{prefix}: klienti={report.clients}, počítadla={report.rate_counters}, "
            f"audit={report.audit_events}; prošlé tokeny={report.expired_tokens}"
        )
