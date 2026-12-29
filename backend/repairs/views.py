from datetime import datetime
from django.core.exceptions import ValidationError as DjangoValidationError
from django.shortcuts import get_object_or_404
from rest_framework import generics, status
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from customers.security import (
    CustomerSessionAuthentication,
    IsActiveCustomer,
    get_authenticated_customer,
)
from .booking_services import (
    AppointmentBookingError,
    create_repair_appointment,
    get_availability_for_date,
    transition_appointment_status,
)
from .models import (
    DeviceBrand,
    DeviceModel,
    DeviceType,
    RepairAppointment,
    RepairCategory,
)
from .security import (
    RepairAppointmentCancelRateThrottle,
    RepairAppointmentCreateRateThrottle,
)
from .serializers import (
    DeviceBrandSerializer,
    DeviceModelSerializer,
    DeviceModelServicesResponseSerializer,
    RepairAppointmentCancelSerializer,
    RepairAppointmentCreateSerializer,
    RepairAppointmentSerializer,
    RepairCategorySerializer,
)
from .services import get_resolved_services_for_model


class DeviceBrandListAPIView(generics.ListAPIView):
    """Public read-only list of active device brands ordered by display_order, name."""

    permission_classes = [AllowAny]
    http_method_names = ['get', 'head', 'options']
    serializer_class = DeviceBrandSerializer

    def get_queryset(self):
        return (
            DeviceBrand.objects
            .filter(is_active=True)
            .order_by('display_order', 'name')
        )


class BrandDeviceModelListAPIView(generics.ListAPIView):
    """Public read-only list of active device models belonging to an active brand."""

    permission_classes = [AllowAny]
    http_method_names = ['get', 'head', 'options']
    serializer_class = DeviceModelSerializer

    def get_queryset(self):
        brand = get_object_or_404(
            DeviceBrand,
            slug=self.kwargs['brand_slug'],
            is_active=True,
        )
        qs = (
            DeviceModel.objects
            .filter(brand=brand, is_active=True)
            .order_by('display_order', 'name')
        )

        device_type = (self.request.query_params.get('device_type') or '').strip()
        if device_type:
            if device_type not in DeviceType.values:
                raise ValidationError(
                    {'device_type': 'Unsupported device type filter.'}
                )
            qs = qs.filter(device_type=device_type)

        return qs


class RepairCategoryListAPIView(generics.ListAPIView):
    """Public read-only list of active repair service categories."""

    permission_classes = [AllowAny]
    http_method_names = ['get', 'head', 'options']
    serializer_class = RepairCategorySerializer

    def get_queryset(self):
        return (
            RepairCategory.objects
            .filter(is_active=True)
            .order_by('display_order', 'name')
        )


class DeviceModelServicesAPIView(APIView):
    """Public read-only repair services and resolved pricing for an active device model."""

    permission_classes = [AllowAny]
    http_method_names = ['get', 'head', 'options']

    def get(self, request, model_slug):
        device_model = get_object_or_404(
            DeviceModel.objects.select_related('brand'),
            slug=model_slug,
            is_active=True,
            brand__is_active=True,
        )
        services = get_resolved_services_for_model(device_model, request=request)
        serializer = DeviceModelServicesResponseSerializer(
            {
                'brand': device_model.brand,
                'device_model': device_model,
                'services': services,
            },
            context={'request': request},
        )
        return Response(serializer.data)


class RepairAppointmentsPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = 'page_size'
    max_page_size = 50

    def get_paginated_response(self, data):
        return Response({
            'count': self.page.paginator.count,
            'next': self.get_next_link(),
            'previous': self.get_previous_link(),
            'page': self.page.number,
            'page_size': self.get_page_size(self.request),
            'total_pages': self.page.paginator.num_pages,
            'results': data,
        })


class RepairAvailabilityAPIView(APIView):
    """Public read-only slot availability for a requested YYYY-MM-DD date in Asia/Kolkata."""

    permission_classes = [AllowAny]
    http_method_names = ['get', 'head', 'options']

    def get(self, request):
        raw_date = (request.query_params.get('date') or '').strip()
        if not raw_date:
            return Response(
                {
                    'detail': 'Query parameter "date" in YYYY-MM-DD format is required.',
                    'date': ['Query parameter "date" in YYYY-MM-DD format is required.'],
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            target_date = datetime.strptime(raw_date, '%Y-%m-%d').date()
        except ValueError:
            return Response(
                {
                    'detail': 'Enter a valid date in YYYY-MM-DD format.',
                    'date': ['Enter a valid date in YYYY-MM-DD format.'],
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            payload = get_availability_for_date(target_date)
        except AppointmentBookingError as exc:
            body = {'detail': exc.message, 'code': exc.code}
            if exc.field != 'detail':
                body[exc.field] = [exc.message]
            return Response(body, status=exc.status_code)

        return Response(payload, status=status.HTTP_200_OK)


class RepairAppointmentListCreateAPIView(APIView):
    """Authenticated customer endpoint to list own appointments or book an in-store slot."""

    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [IsActiveCustomer]
    http_method_names = ['get', 'post', 'head', 'options']

    def get_throttles(self):
        if self.request.method == 'POST':
            return [RepairAppointmentCreateRateThrottle()]
        return []

    def get(self, request):
        customer = get_authenticated_customer(request)
        queryset = (
            RepairAppointment.objects
            .filter(customer=customer)
            .select_related('device_model', 'repair_category')
            .order_by('-created_at', '-id')
        )
        paginator = RepairAppointmentsPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = RepairAppointmentSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    def post(self, request):
        customer = get_authenticated_customer(request)
        serializer = RepairAppointmentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            appointment = create_repair_appointment(
                customer=customer,
                device_model=data['device_model'],
                repair_category=data['repair_category'],
                appointment_date=data['appointment_date'],
                start_time=data['start_time'],
                issue_description=data.get('issue_description', ''),
            )
        except AppointmentBookingError as exc:
            body = {'detail': exc.message, 'code': exc.code}
            if exc.field != 'detail':
                body[exc.field] = [exc.message]
            return Response(body, status=exc.status_code)

        return Response(
            RepairAppointmentSerializer(appointment).data,
            status=status.HTTP_201_CREATED,
        )


class RepairAppointmentDetailAPIView(APIView):
    """Retrieve one repair appointment belonging to the authenticated customer."""

    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [IsActiveCustomer]
    http_method_names = ['get', 'head', 'options']

    def get(self, request, reference):
        customer = get_authenticated_customer(request)
        appointment = get_object_or_404(
            RepairAppointment.objects.select_related('device_model', 'repair_category'),
            reference_number=reference,
            customer=customer,
        )
        return Response(
            RepairAppointmentSerializer(appointment).data,
            status=status.HTTP_200_OK,
        )


class RepairAppointmentCancelAPIView(APIView):
    """Cancel an eligible appointment belonging to the authenticated customer."""

    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [IsActiveCustomer]
    throttle_classes = [RepairAppointmentCancelRateThrottle]
    http_method_names = ['post', 'options']

    def post(self, request, reference):
        customer = get_authenticated_customer(request)
        appointment = get_object_or_404(
            RepairAppointment.objects.select_related('device_model', 'repair_category'),
            reference_number=reference,
            customer=customer,
        )
        serializer = RepairAppointmentCancelSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            updated = transition_appointment_status(
                appointment,
                RepairAppointment.AppointmentStatus.CANCELLED,
                actor=customer.user,
                reason=serializer.validated_data.get('reason', ''),
                allow_same_status=False,
            )
        except DjangoValidationError as exc:
            msg = exc.messages[0] if getattr(exc, 'messages', None) else str(exc)
            return Response({'detail': msg}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            RepairAppointmentSerializer(updated).data,
            status=status.HTTP_200_OK,
        )
