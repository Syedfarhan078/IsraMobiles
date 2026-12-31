from django.urls import path
from .views import (
    MyOrderCancelAPIView,
    MyOrderDetailAPIView,
    MyOrderListAPIView,
    OrderCreateAPIView,
    checkout_config,
    delivery_quote,
)

urlpatterns = [
    path('orders/config/', checkout_config, name='orders-config'),
    path('orders/delivery-quote/', delivery_quote, name='orders-delivery-quote'),
    path('orders/my/', MyOrderListAPIView.as_view(), name='my-orders-list'),
    path(
        'orders/my/<str:order_number>/cancel/',
        MyOrderCancelAPIView.as_view(),
        name='my-orders-cancel',
    ),
    path(
        'orders/my/<str:order_number>/',
        MyOrderDetailAPIView.as_view(),
        name='my-orders-detail',
    ),
    path('orders/', OrderCreateAPIView.as_view(), name='order-create'),
]
