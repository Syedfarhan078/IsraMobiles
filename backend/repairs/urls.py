from django.urls import path
from .views import (
    BrandDeviceModelListAPIView,
    DeviceBrandListAPIView,
    DeviceModelServicesAPIView,
    RepairAppointmentCancelAPIView,
    RepairAppointmentDetailAPIView,
    RepairAppointmentListCreateAPIView,
    RepairAvailabilityAPIView,
    RepairCategoryListAPIView,
)

urlpatterns = [
    path('repairs/brands/', DeviceBrandListAPIView.as_view(), name='repair-brand-list'),
    path(
        'repairs/brands/<slug:brand_slug>/models/',
        BrandDeviceModelListAPIView.as_view(),
        name='repair-brand-model-list',
    ),
    path(
        'repairs/categories/',
        RepairCategoryListAPIView.as_view(),
        name='repair-category-list',
    ),
    path(
        'repairs/models/<slug:model_slug>/services/',
        DeviceModelServicesAPIView.as_view(),
        name='repair-model-services',
    ),
    path(
        'repairs/availability/',
        RepairAvailabilityAPIView.as_view(),
        name='repair-availability',
    ),
    path(
        'repairs/appointments/',
        RepairAppointmentListCreateAPIView.as_view(),
        name='repair-appointment-list-create',
    ),
    path(
        'repairs/appointments/<str:reference>/',
        RepairAppointmentDetailAPIView.as_view(),
        name='repair-appointment-detail',
    ),
    path(
        'repairs/appointments/<str:reference>/cancel/',
        RepairAppointmentCancelAPIView.as_view(),
        name='repair-appointment-cancel',
    ),
]
