from rest_framework import serializers
from .models import (
    DeviceBrand,
    DeviceModel,
    RepairAppointment,
    RepairCategory,
)
from .services import resolve_repair_media_url


class DeviceBrandSerializer(serializers.ModelSerializer):
    logo_url = serializers.SerializerMethodField()

    class Meta:
        model = DeviceBrand
        fields = [
            'id',
            'name',
            'slug',
            'logo_url',
            'description',
        ]

    def get_logo_url(self, obj):
        return resolve_repair_media_url(obj.logo, request=self.context.get('request'))


class DeviceModelSerializer(serializers.ModelSerializer):
    device_type_display = serializers.CharField(
        source='get_device_type_display',
        read_only=True,
    )
    image_url = serializers.SerializerMethodField()

    class Meta:
        model = DeviceModel
        fields = [
            'id',
            'name',
            'slug',
            'device_type',
            'device_type_display',
            'release_year',
            'image_url',
        ]

    def get_image_url(self, obj):
        return resolve_repair_media_url(obj.image, request=self.context.get('request'))


class RepairCategorySerializer(serializers.ModelSerializer):
    image_url = serializers.SerializerMethodField()

    class Meta:
        model = RepairCategory
        fields = [
            'id',
            'name',
            'slug',
            'description',
            'icon',
            'image_url',
        ]

    def get_image_url(self, obj):
        return resolve_repair_media_url(obj.image, request=self.context.get('request'))


class ResolvedRepairServiceSerializer(serializers.Serializer):
    repair_category_id = serializers.IntegerField()
    repair_category_name = serializers.CharField()
    repair_category_slug = serializers.SlugField()
    repair_category_icon = serializers.CharField(allow_blank=True)
    repair_category_image_url = serializers.CharField(allow_blank=True)
    description = serializers.CharField(allow_blank=True)
    price_type = serializers.CharField()
    price = serializers.CharField(allow_null=True)
    price_label = serializers.CharField()
    estimated_duration_minutes = serializers.IntegerField(allow_null=True)
    warranty_days = serializers.IntegerField(allow_null=True)
    part_quality = serializers.CharField(allow_null=True)
    part_quality_display = serializers.CharField(allow_null=True)
    pricing_source = serializers.CharField()
    is_available = serializers.BooleanField()


class DeviceModelServicesResponseSerializer(serializers.Serializer):
    brand = DeviceBrandSerializer(read_only=True)
    device_model = DeviceModelSerializer(read_only=True)
    services = ResolvedRepairServiceSerializer(many=True, read_only=True)


class RepairAppointmentCreateSerializer(serializers.Serializer):
    device_model_id = serializers.IntegerField(required=False, min_value=1)
    device_model_slug = serializers.SlugField(required=False, allow_blank=False)
    repair_category_id = serializers.IntegerField(required=False, min_value=1)
    repair_category_slug = serializers.SlugField(required=False, allow_blank=False)
    appointment_date = serializers.DateField()
    start_time = serializers.TimeField()
    issue_description = serializers.CharField(
        max_length=1500,
        required=False,
        allow_blank=True,
        default='',
    )

    def validate(self, attrs):
        errors = {}
        dm_id = attrs.get('device_model_id')
        dm_slug = (attrs.get('device_model_slug') or '').strip()
        if not dm_id and not dm_slug:
            errors['device_model'] = 'Select a device model (device_model_id or device_model_slug).'
        else:
            dm_qs = DeviceModel.objects.select_related('brand').filter(
                is_active=True,
                brand__is_active=True,
            )
            if dm_id and dm_slug:
                device_model = dm_qs.filter(pk=dm_id, slug=dm_slug).first()
            elif dm_id:
                device_model = dm_qs.filter(pk=dm_id).first()
            else:
                device_model = dm_qs.filter(slug=dm_slug).first()

            if device_model is None:
                errors['device_model'] = 'Selected device model does not exist or is inactive.'
            else:
                attrs['device_model'] = device_model

        cat_id = attrs.get('repair_category_id')
        cat_slug = (attrs.get('repair_category_slug') or '').strip()
        if not cat_id and not cat_slug:
            errors['repair_category'] = (
                'Select a repair category (repair_category_id or repair_category_slug).'
            )
        else:
            cat_qs = RepairCategory.objects.filter(is_active=True)
            if cat_id and cat_slug:
                category = cat_qs.filter(pk=cat_id, slug=cat_slug).first()
            elif cat_id:
                category = cat_qs.filter(pk=cat_id).first()
            else:
                category = cat_qs.filter(slug=cat_slug).first()

            if category is None:
                errors['repair_category'] = (
                    'Selected repair category does not exist or is inactive.'
                )
            else:
                attrs['repair_category'] = category

        if errors:
            raise serializers.ValidationError(errors)

        attrs['issue_description'] = (attrs.get('issue_description') or '').strip()
        return attrs


class RepairAppointmentCancelSerializer(serializers.Serializer):
    reason = serializers.CharField(
        max_length=500,
        required=False,
        allow_blank=True,
        default='',
    )

    def validate_reason(self, value):
        return (value or '').strip()


class RepairAppointmentSerializer(serializers.ModelSerializer):
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    device_model_id = serializers.IntegerField(read_only=True)
    device_model_slug = serializers.CharField(source='device_model.slug', read_only=True)
    repair_category_id = serializers.IntegerField(read_only=True)
    repair_category_slug = serializers.CharField(source='repair_category.slug', read_only=True)
    brand_name = serializers.CharField(source='brand_name_snapshot', read_only=True)
    device_model_name = serializers.CharField(source='device_model_name_snapshot', read_only=True)
    repair_category_name = serializers.CharField(
        source='repair_category_name_snapshot',
        read_only=True,
    )
    price_type_display = serializers.CharField(source='get_price_type_display', read_only=True)
    pricing_source_display = serializers.CharField(
        source='get_pricing_source_display',
        read_only=True,
    )
    part_quality = serializers.SerializerMethodField()
    quoted_price = serializers.SerializerMethodField()

    class Meta:
        model = RepairAppointment
        fields = [
            'reference_number',
            'status',
            'status_display',
            'appointment_date',
            'start_time',
            'end_time',
            'device_model_id',
            'device_model_slug',
            'brand_name',
            'device_model_name',
            'repair_category_id',
            'repair_category_slug',
            'repair_category_name',
            'issue_description',
            'price_type',
            'price_type_display',
            'quoted_price',
            'pricing_source',
            'pricing_source_display',
            'pricing_description',
            'estimated_duration_minutes',
            'warranty_days',
            'part_quality',
            'cancellation_reason',
            'cancelled_at',
            'created_at',
            'updated_at',
        ]

    def get_part_quality(self, obj):
        return obj.part_quality or None

    def get_quoted_price(self, obj):
        if obj.price_type not in (
            RepairAppointment.AppointmentPriceType.FIXED,
            RepairAppointment.AppointmentPriceType.STARTING_FROM,
        ):
            return None
        if obj.quoted_price is None:
            return None
        return f'{obj.quoted_price:.2f}'
