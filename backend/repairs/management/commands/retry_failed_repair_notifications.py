from django.core.management.base import BaseCommand
from repairs.notifications import retry_failed_repair_notifications


class Command(BaseCommand):
    help = 'Safely retry failed repair appointment customer and staff email notifications.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--limit',
            type=int,
            default=100,
            help='Maximum number of failed notification logs to process in one run.',
        )

    def handle(self, *args, **options):
        limit = max(1, int(options.get('limit') or 100))
        summary = retry_failed_repair_notifications(limit=limit)
        self.stdout.write(
            self.style.SUCCESS(
                f"Checked {summary['checked']} failed repair notification(s): "
                f"{summary['sent']} sent, {summary['failed']} still failing."
            )
        )
