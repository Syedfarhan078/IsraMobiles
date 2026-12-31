import logging
from django.core.management.base import BaseCommand
from django.utils import timezone
from payments.services import (
    evaluate_unpaid_order_expiry,
    expire_unpaid_order_with_outcome,
    get_expired_unpaid_order_candidate_ids,
)

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        'Expire eligible unpaid Razorpay and UPI QR orders whose payment window '
        'has elapsed, releasing reserved stock once.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Inspect and report eligible unpaid orders without modifying orders, stock, or emails.',
        )
        parser.add_argument(
            '--limit',
            type=int,
            default=100,
            help='Maximum candidate orders to inspect per execution.',
        )

    def handle(self, *args, **options):
        dry_run = bool(options.get('dry_run'))
        limit = max(1, int(options.get('limit') or 100))
        now = timezone.now()

        candidate_ids = get_expired_unpaid_order_candidate_ids(
            at_time=now,
            limit=limit,
        )

        expired_count = 0
        skipped_count = 0
        failed_count = 0

        for order_id in candidate_ids:
            try:
                if dry_run:
                    outcome, reason = evaluate_unpaid_order_expiry(order_id, at_time=now)
                    if outcome == 'would_expire':
                        expired_count += 1
                        logger.info(
                            '[DRY-RUN] Order id=%s would expire (%s)',
                            order_id,
                            reason,
                        )
                    else:
                        skipped_count += 1
                        logger.info(
                            '[DRY-RUN] Order id=%s skipped (%s)',
                            order_id,
                            reason,
                        )
                else:
                    outcome = expire_unpaid_order_with_outcome(
                        order_id,
                        at_time=now,
                        skip_locked=True,
                        require_past_deadline=True,
                    )
                    if outcome == 'expired':
                        expired_count += 1
                        logger.info(
                            'Expired unpaid online order id=%s and released reserved stock.',
                            order_id,
                        )
                    else:
                        skipped_count += 1
                        logger.info(
                            'Skipped unpaid order expiry id=%s (%s).',
                            order_id,
                            outcome,
                        )
            except Exception as exc:
                failed_count += 1
                logger.exception(
                    'Failed processing unpaid order expiry id=%s: %s',
                    order_id,
                    type(exc).__name__,
                )

        if dry_run:
            summary = (
                f'[DRY RUN] Checked {len(candidate_ids)} candidate(s): '
                f'{expired_count} would expire, {skipped_count} skipped, {failed_count} failed.'
            )
            self.stdout.write(self.style.WARNING(summary))
        else:
            summary = (
                f'Expired and released stock for {expired_count} unpaid online order(s) '
                f'(checked={len(candidate_ids)}, skipped={skipped_count}, failed={failed_count}).'
            )
            self.stdout.write(self.style.SUCCESS(summary))
