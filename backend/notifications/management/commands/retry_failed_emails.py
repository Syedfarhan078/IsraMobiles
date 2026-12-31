from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from notifications.models import EmailOutbox
from notifications.outbox import retry_eligible_email_outbox_entries
from repairs.models import RepairNotificationLog
from repairs.notifications import (
    get_retryable_repair_notification_q,
)


def _bridge_unlinked_retryable_repair_logs():
    """
    Create EmailOutbox entries for any pre-Phase-2A FAILED/stale-SENDING RepairNotificationLog
    rows that predate the unified outbox, without ever touching historical SENT logs.
    """
    legacy_logs = list(
        RepairNotificationLog.objects
        .select_related('appointment', 'appointment__customer')
        .filter(
            get_retryable_repair_notification_q(),
            email_outbox_entry__isnull=True,
        )
        .order_by('created_at', 'id')
    )
    now = timezone.now()
    for log_obj in legacy_logs:
        with transaction.atomic():
            if EmailOutbox.objects.filter(repair_log=log_obj).exists():
                continue
            status_val = (
                EmailOutbox.Status.SENDING
                if log_obj.status == RepairNotificationLog.DeliveryStatus.SENDING
                else EmailOutbox.Status.FAILED
            )
            EmailOutbox.objects.get_or_create(
                idempotency_key=f'repairs:{log_obj.idempotency_key}',
                defaults={
                    'customer': getattr(log_obj.appointment, 'customer', None),
                    'repair_appointment': log_obj.appointment,
                    'repair_log': log_obj,
                    'audience': log_obj.audience,
                    'source_app': EmailOutbox.SourceApp.REPAIRS,
                    'source_entity_id': f'repair:{log_obj.appointment_id}',
                    'event_type': log_obj.event_type,
                    'recipient_email': log_obj.recipient_email,
                    'subject': log_obj.subject,
                    'context_data': (
                        log_obj.context_flags
                        if isinstance(log_obj.context_flags, dict)
                        else {}
                    ),
                    'status': status_val,
                    'attempt_count': log_obj.attempt_count,
                    'last_attempt_at': log_obj.last_attempt_at,
                    'next_retry_at': now if status_val == EmailOutbox.Status.FAILED else None,
                    'failure_reason': log_obj.last_error,
                },
            )


class Command(BaseCommand):
    help = 'Safely retry eligible failed or stale transactional emails via EmailOutbox.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--limit',
            type=int,
            default=50,
            help='Maximum number of eligible outbox entries to process in this run.',
        )
        parser.add_argument(
            '--ignore-backoff',
            action='store_true',
            help='Retry due/non-permanent FAILED entries immediately regardless of next_retry_at.',
        )

    def handle(self, *args, **options):
        limit = max(1, int(options.get('limit') or 50))
        ignore_backoff = bool(options.get('ignore_backoff'))

        _bridge_unlinked_retryable_repair_logs()
        stats = retry_eligible_email_outbox_entries(
            limit=limit,
            ignore_backoff=ignore_backoff,
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"Checked {stats['checked']} email outbox entries: "
                f"{stats['accepted']} accepted, {stats['failed']} failed, "
                f"{stats['unknown']} unknown, {stats['skipped']} skipped."
            )
        )
