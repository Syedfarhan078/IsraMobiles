from django.urls import path
from .views import (
    BrevoWebhookAPIView,
    NotificationListAPIView,
    NotificationMarkAllReadAPIView,
    NotificationMarkReadAPIView,
    NotificationUnreadCountAPIView,
)

urlpatterns = [
    path('notifications/', NotificationListAPIView.as_view(), name='notification-list'),
    path(
        'notifications/unread-count/',
        NotificationUnreadCountAPIView.as_view(),
        name='notification-unread-count',
    ),
    path(
        'notifications/read-all/',
        NotificationMarkAllReadAPIView.as_view(),
        name='notification-mark-all-read',
    ),
    path(
        'notifications/<int:notification_id>/read/',
        NotificationMarkReadAPIView.as_view(),
        name='notification-mark-read',
    ),
    path(
        'notifications/webhooks/brevo/',
        BrevoWebhookAPIView.as_view(),
        name='brevo-webhook',
    ),
]
