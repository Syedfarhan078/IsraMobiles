from datetime import datetime, timezone as dt_timezone
import hashlib
import hmac

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from rest_framework import generics, status
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from customers.security import (
    CustomerSessionAuthentication,
    IsActiveCustomer,
    get_authenticated_customer,
)
from .models import EmailOutbox, EmailWebhookEvent, Notification
from .serializers import NotificationSerializer


class NotificationsPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = 'page_size'
    max_page_size = 50

    def get_paginated_response(self, data):
        unread_count = getattr(self, 'unread_count', 0)
        return Response({
            'count': self.page.paginator.count,
            'unread_count': unread_count,
            'next': self.get_next_link(),
            'previous': self.get_previous_link(),
            'page': self.page.number,
            'page_size': self.get_page_size(self.request),
            'total_pages': self.page.paginator.num_pages,
            'results': data,
        })


class NotificationListAPIView(generics.ListAPIView):
    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [IsActiveCustomer]
    serializer_class = NotificationSerializer
    pagination_class = NotificationsPagination

    def get_queryset(self):
        customer = get_authenticated_customer(self.request)
        queryset = (
            Notification.objects
            .filter(customer=customer)
            .select_related('order')
            .order_by('-created_at', '-id')
        )
        unread_param = (self.request.query_params.get('unread') or '').strip().lower()
        if unread_param in ('1', 'true', 'yes'):
            queryset = queryset.filter(is_read=False)
        return queryset

    def list(self, request, *args, **kwargs):
        customer = get_authenticated_customer(request)
        self.paginator.unread_count = Notification.objects.filter(
            customer=customer,
            is_read=False,
        ).count()
        return super().list(request, *args, **kwargs)


class NotificationUnreadCountAPIView(APIView):
    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [IsActiveCustomer]

    def get(self, request):
        customer = get_authenticated_customer(request)
        unread_count = Notification.objects.filter(
            customer=customer,
            is_read=False,
        ).count()
        return Response({'unread_count': unread_count}, status=status.HTTP_200_OK)


class NotificationMarkReadAPIView(APIView):
    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [IsActiveCustomer]

    def post(self, request, notification_id):
        customer = get_authenticated_customer(request)
        with transaction.atomic():
            notification = get_object_or_404(
                Notification.objects.select_for_update(),
                pk=notification_id,
                customer=customer,
            )
            notification.mark_as_read()
            unread_count = Notification.objects.filter(
                customer=customer,
                is_read=False,
            ).count()

        return Response(
            {
                'notification': NotificationSerializer(notification).data,
                'unread_count': unread_count,
            },
            status=status.HTTP_200_OK,
        )


class NotificationMarkAllReadAPIView(APIView):
    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [IsActiveCustomer]

    def post(self, request):
        customer = get_authenticated_customer(request)
        with transaction.atomic():
            now = timezone.now()
            updated_count = (
                Notification.objects
                .filter(customer=customer, is_read=False)
                .update(is_read=True, read_at=now)
            )
        return Response(
            {
                'marked_read': updated_count,
                'unread_count': 0,
            },
            status=status.HTTP_200_OK,
        )


def _parse_webhook_timestamp(raw_value):
    if raw_value is None or raw_value == '':
        return None
    if isinstance(raw_value, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw_value), tz=dt_timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    text = str(raw_value).strip()
    if text.isdigit():
        try:
            return datetime.fromtimestamp(int(text), tz=dt_timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    parsed = parse_datetime(text)
    if parsed is not None and timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, dt_timezone.utc)
    return parsed


def _make_webhook_dedup_key(clean_msg_id: str, event_name: str, raw_ts) -> str:
    raw_key = f'brevo:{clean_msg_id}:{event_name}:{raw_ts or ""}'
    if len(raw_key) <= 240:
        return raw_key
    digest = hashlib.sha256(raw_key.encode('utf-8')).hexdigest()
    return f'brevo:{event_name}:{digest}'[:255]


@method_decorator(csrf_exempt, name='dispatch')
class BrevoWebhookAPIView(APIView):
    """
    Fail-closed receiver for Brevo transactional email delivery webhooks.
    Requires BREVO_WEBHOOK_TOKEN bearer authentication; rejects requests
    whenever unconfigured (503) or unauthorized (401/403).
    """

    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        expected_token = str(getattr(settings, 'BREVO_WEBHOOK_TOKEN', '') or '').strip()
        if not expected_token:
            return Response(
                {'detail': 'Brevo webhook authentication is not configured.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        auth_header = str(request.META.get('HTTP_AUTHORIZATION', '') or '').strip()
        parts = auth_header.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != 'bearer':
            return Response(
                {'detail': 'Bearer webhook token is required.'},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        if not hmac.compare_digest(parts[1].strip(), expected_token):
            return Response(
                {'detail': 'Invalid webhook token.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        payload = request.data
        events = payload if isinstance(payload, list) else [payload] if isinstance(payload, dict) else None
        if not events:
            return Response(
                {'detail': 'Invalid webhook payload.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        processed = 0
        duplicates = 0
        unmatched = 0

        for item in events:
            if not isinstance(item, dict):
                return Response(
                    {'detail': 'Invalid webhook event entry.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            event_name = str(item.get('event') or '').strip().lower()[:64]
            raw_msg_id = str(item.get('message-id') or item.get('messageId') or '').strip()[:255]
            if not event_name or not raw_msg_id:
                return Response(
                    {'detail': 'Missing event type or message-id.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            clean_msg_id = raw_msg_id.strip('<>')
            raw_ts = item.get('ts_event') if item.get('ts_event') is not None else item.get('ts')
            event_dt = _parse_webhook_timestamp(raw_ts)
            dedup_key = _make_webhook_dedup_key(clean_msg_id, event_name, raw_ts)
            recipient = str(item.get('email') or '').strip().lower()[:254]
            raw_reason = str(item.get('reason') or item.get('tag') or '')[:500]

            try:
                with transaction.atomic():
                    webhook_event, created = EmailWebhookEvent.objects.get_or_create(
                        dedup_key=dedup_key,
                        defaults={
                            'provider': 'brevo',
                            'message_id': raw_msg_id,
                            'event_type': event_name,
                            'recipient_email': recipient,
                            'event_timestamp': event_dt,
                            'raw_reason': raw_reason,
                        },
                    )
                    if not created:
                        duplicates += 1
                        continue

                    outbox_entry = None
                    if recipient:
                        outbox_entry = (
                            EmailOutbox.objects
                            .select_for_update()
                            .filter(
                                Q(provider_message_id=raw_msg_id)
                                | Q(provider_message_id=clean_msg_id)
                                | Q(provider_message_id=f'<{clean_msg_id}>'),
                                provider_name='brevo',
                                recipient_email__iexact=recipient,
                            )
                            .order_by('-created_at')
                            .first()
                        )

                    if outbox_entry is not None:
                        webhook_event.outbox_entry = outbox_entry
                        webhook_event.save(update_fields=['outbox_entry'])

                        if event_name == 'delivered':
                            if outbox_entry.status != EmailOutbox.Status.DELIVERED:
                                outbox_entry.status = EmailOutbox.Status.DELIVERED
                                outbox_entry.delivered_at = event_dt or timezone.now()
                                if outbox_entry.provider_accepted_at is None:
                                    outbox_entry.provider_accepted_at = event_dt or timezone.now()
                                outbox_entry.next_retry_at = None
                                outbox_entry.save(
                                    update_fields=[
                                        'status',
                                        'delivered_at',
                                        'provider_accepted_at',
                                        'next_retry_at',
                                        'updated_at',
                                    ]
                                )
                        elif event_name in ('hard_bounce', 'blocked', 'invalid_email', 'error'):
                            if outbox_entry.status != EmailOutbox.Status.DELIVERED:
                                detail = f'Brevo webhook {event_name}'
                                if raw_reason:
                                    detail = f'{detail}: {raw_reason}'
                                outbox_entry.status = EmailOutbox.Status.FAILED
                                outbox_entry.next_retry_at = None
                                outbox_entry.failure_reason = detail[:1000]
                                outbox_entry.save(
                                    update_fields=[
                                        'status',
                                        'next_retry_at',
                                        'failure_reason',
                                        'updated_at',
                                    ]
                                )
                        processed += 1
                    else:
                        unmatched += 1
            except IntegrityError:
                duplicates += 1

        return Response(
            {
                'status': 'ok',
                'processed': processed,
                'duplicates': duplicates,
                'unmatched': unmatched,
            },
            status=status.HTTP_200_OK,
        )
