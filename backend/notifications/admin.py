from django.contrib import admin, messages
from .models import EmailOutbox, EmailWebhookEvent, Notification
from .outbox import dispatch_email_outbox_entry


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = (
        'created_at',
        'customer',
        'notification_type',
        'title',
        'order',
        'is_read',
        'read_at',
    )
    list_filter = ('notification_type', 'is_read', 'created_at')
    search_fields = (
        'customer__email',
        'customer__mobile_number',
        'title',
        'message',
        'order__order_number',
    )
    list_select_related = ('customer', 'order')
    readonly_fields = (
        'customer',
        'notification_type',
        'title',
        'message',
        'order',
        'event_key',
        'is_read',
        'created_at',
        'read_at',
    )
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.action(description='Safely retry selected failed/pending email outbox entries')
def retry_failed_outbox_action(modeladmin, request, queryset):
    accepted = 0
    failed = 0
    skipped = 0

    for entry in queryset.order_by('created_at', 'id'):
        if entry.status in (
            EmailOutbox.Status.ACCEPTED_BY_PROVIDER,
            EmailOutbox.Status.DELIVERED,
            EmailOutbox.Status.UNKNOWN,
        ):
            skipped += 1
            continue

        result = dispatch_email_outbox_entry(
            entry.id,
            allow_retry_failed=True,
            ignore_backoff=True,
        )
        if result is None:
            skipped += 1
        elif result.status in (
            EmailOutbox.Status.ACCEPTED_BY_PROVIDER,
            EmailOutbox.Status.DELIVERED,
        ):
            accepted += 1
        else:
            failed += 1

    modeladmin.message_user(
        request,
        (
            f'Outbox retry complete: {accepted} accepted, '
            f'{failed} failed/unknown, {skipped} skipped.'
        ),
        level=messages.WARNING if failed else messages.SUCCESS,
    )


@admin.register(EmailOutbox)
class EmailOutboxAdmin(admin.ModelAdmin):
    list_display = (
        'created_at',
        'source_app',
        'event_type',
        'audience',
        'recipient_email',
        'status',
        'provider_name',
        'attempt_count',
        'next_retry_at',
        'provider_accepted_at',
        'delivered_at',
    )
    list_filter = (
        'status',
        'source_app',
        'event_type',
        'audience',
        'provider_name',
        'created_at',
    )
    search_fields = (
        'recipient_email',
        'source_entity_id',
        'provider_message_id',
        'idempotency_key',
        'order__order_number',
        'repair_appointment__reference_number',
    )
    list_select_related = ('customer', 'order', 'repair_appointment', 'repair_log')
    readonly_fields = (
        'customer',
        'order',
        'repair_appointment',
        'repair_log',
        'audience',
        'source_app',
        'source_entity_id',
        'event_type',
        'recipient_email',
        'idempotency_key',
        'status',
        'provider_name',
        'provider_message_id',
        'subject',
        'context_data',
        'attempt_count',
        'last_attempt_at',
        'next_retry_at',
        'failure_reason',
        'provider_accepted_at',
        'delivered_at',
        'created_at',
        'updated_at',
    )
    actions = [retry_failed_outbox_action]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(EmailWebhookEvent)
class EmailWebhookEventAdmin(admin.ModelAdmin):
    list_display = (
        'received_at',
        'provider',
        'event_type',
        'recipient_email',
        'message_id',
        'outbox_entry',
        'event_timestamp',
    )
    list_filter = ('provider', 'event_type', 'received_at')
    search_fields = ('message_id', 'recipient_email', 'dedup_key', 'raw_reason')
    list_select_related = ('outbox_entry',)
    readonly_fields = (
        'provider',
        'message_id',
        'event_type',
        'dedup_key',
        'recipient_email',
        'event_timestamp',
        'raw_reason',
        'outbox_entry',
        'received_at',
    )
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
