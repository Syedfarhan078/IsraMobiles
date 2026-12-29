from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.html import format_html
from catalogue.services import generate_unique_slug
from .booking_services import (
    get_allowed_next_appointment_statuses,
    transition_appointment_status,
    validate_appointment_status_transition,
)
from .models import (
    DeviceBrand,
    DeviceModel,
    GeneralRepairPrice,
    ModelRepairPrice,
    RepairAppointment,
    RepairCategory,
    RepairClosedDate,
    RepairNotificationLog,
    RepairScheduleConfig,
    RepairWeeklyHours,
)
from .notifications import (
    get_retryable_repair_notification_q,
    retry_repair_notification_log,
)


def _render_image_badge(image_field, alt_text, *, max_width=36, max_height=36, empty_text='—'):
    """Render a compact admin thumbnail or preview without failing on missing URLs."""
    if image_field and getattr(image_field, 'name', ''):
        try:
            url = image_field.url
        except Exception:
            return empty_text
        if url:
            return format_html(
                '<img src="{}" alt="{}" style="max-width:{}px;max-height:{}px;object-fit:contain;border:1px solid #d5d0c5;background:#fff;padding:2px;" />',
                url,
                alt_text,
                max_width,
                max_height,
            )
    return empty_text


class AutoSlugAdminForm(forms.ModelForm):
    """Shared admin form mixin that auto-fills URL slug from name when omitted."""

    slug = forms.SlugField(
        required=False,
        max_length=140,
        label='Web URL Slug (Auto-filled)',
        help_text='Optional — automatically generated if left blank.',
    )
    slug_max_length = 100

    def _build_slug_seed(self, cleaned):
        return (cleaned.get('name') or '').strip()

    def clean(self):
        cleaned = super().clean()
        slug = (cleaned.get('slug') or '').strip()
        seed = self._build_slug_seed(cleaned)
        if seed and not slug:
            cleaned['slug'] = generate_unique_slug(
                self._meta.model,
                seed,
                exclude_pk=self.instance.pk if self.instance and self.instance.pk else None,
                max_length=self.slug_max_length,
            )
        return cleaned


class DeviceBrandAdminForm(AutoSlugAdminForm):
    slug_max_length = 100

    class Meta:
        model = DeviceBrand
        fields = ('name', 'logo', 'description', 'is_active', 'display_order', 'slug')


@admin.register(DeviceBrand)
class DeviceBrandAdmin(admin.ModelAdmin):
    form = DeviceBrandAdminForm
    list_display = ('name', 'logo_thumbnail', 'is_active', 'display_order', 'updated_at')
    list_editable = ('display_order',)
    list_filter = ('is_active',)
    search_fields = ('name', 'slug', 'description')
    ordering = ('display_order', 'name')
    prepopulated_fields = {'slug': ('name',)}
    readonly_fields = ('logo_preview', 'created_at', 'updated_at')
    fieldsets = (
        (
            'Brand Details',
            {
                'fields': ('name', 'description', 'is_active', 'display_order'),
            },
        ),
        (
            'Brand Logo (Optional)',
            {
                'fields': ('logo', 'logo_preview'),
            },
        ),
        (
            'Web URL Slug & Audit',
            {
                'classes': ('collapse',),
                'fields': ('slug', 'created_at', 'updated_at'),
            },
        ),
    )

    @admin.display(description='Logo')
    def logo_thumbnail(self, obj):
        return _render_image_badge(obj.logo, obj.name, max_width=32, max_height=32)

    @admin.display(description='Current Logo Preview')
    def logo_preview(self, obj):
        if not obj:
            return 'Upload a JPG, PNG, or WEBP logo above (optional).'
        return _render_image_badge(
            obj.logo,
            obj.name,
            max_width=140,
            max_height=72,
            empty_text='Upload a JPG, PNG, or WEBP logo above (optional).',
        )


class DeviceModelAdminForm(AutoSlugAdminForm):
    slug_max_length = 140

    class Meta:
        model = DeviceModel
        fields = (
            'brand',
            'name',
            'device_type',
            'release_year',
            'image',
            'is_active',
            'display_order',
            'slug',
        )

    def _build_slug_seed(self, cleaned):
        brand = cleaned.get('brand')
        name = (cleaned.get('name') or '').strip()
        if brand and name:
            return f'{brand.name} {name}'
        return name


class ModelRepairPriceInline(admin.TabularInline):
    model = ModelRepairPrice
    extra = 0
    autocomplete_fields = ('repair_category',)
    fields = (
        'repair_category',
        'price_type',
        'price',
        'part_quality',
        'estimated_duration_minutes',
        'warranty_days',
        'is_available',
    )


@admin.register(DeviceModel)
class DeviceModelAdmin(admin.ModelAdmin):
    form = DeviceModelAdminForm
    list_display = (
        'name',
        'brand',
        'device_type',
        'release_year',
        'image_thumbnail',
        'is_active',
        'display_order',
    )
    list_editable = ('display_order',)
    list_filter = ('brand', 'device_type', 'is_active')
    search_fields = ('name', 'slug', 'brand__name')
    list_select_related = ('brand',)
    autocomplete_fields = ('brand',)
    readonly_fields = ('image_preview', 'created_at', 'updated_at')
    fieldsets = (
        (
            'Device Model Details',
            {
                'fields': (
                    'brand',
                    'name',
                    'device_type',
                    'release_year',
                    'is_active',
                    'display_order',
                ),
            },
        ),
        (
            'Device Image (Optional)',
            {
                'fields': ('image', 'image_preview'),
            },
        ),
        (
            'Web URL Slug & Audit',
            {
                'classes': ('collapse',),
                'fields': ('slug', 'created_at', 'updated_at'),
            },
        ),
    )
    inlines = [ModelRepairPriceInline]

    @admin.display(description='Image')
    def image_thumbnail(self, obj):
        return _render_image_badge(obj.image, str(obj), max_width=36, max_height=36)

    @admin.display(description='Current Image Preview')
    def image_preview(self, obj):
        if not obj:
            return 'Upload a JPG, PNG, or WEBP device photo above (optional).'
        return _render_image_badge(
            obj.image,
            str(obj),
            max_width=160,
            max_height=120,
            empty_text='Upload a JPG, PNG, or WEBP device photo above (optional).',
        )


class RepairCategoryAdminForm(AutoSlugAdminForm):
    slug_max_length = 120

    class Meta:
        model = RepairCategory
        fields = (
            'name',
            'description',
            'icon',
            'image',
            'is_active',
            'display_order',
            'slug',
        )


@admin.register(RepairCategory)
class RepairCategoryAdmin(admin.ModelAdmin):
    form = RepairCategoryAdminForm
    list_display = ('name', 'icon', 'image_thumbnail', 'is_active', 'display_order')
    list_editable = ('display_order',)
    list_filter = ('is_active',)
    search_fields = ('name', 'slug', 'description', 'icon')
    ordering = ('display_order', 'name')
    prepopulated_fields = {'slug': ('name',)}
    readonly_fields = ('image_preview', 'created_at', 'updated_at')
    fieldsets = (
        (
            'Repair Category Details',
            {
                'fields': ('name', 'description', 'is_active', 'display_order'),
            },
        ),
        (
            'Icon & Image (Optional)',
            {
                'fields': ('icon', 'image', 'image_preview'),
            },
        ),
        (
            'Web URL Slug & Audit',
            {
                'classes': ('collapse',),
                'fields': ('slug', 'created_at', 'updated_at'),
            },
        ),
    )

    @admin.display(description='Image')
    def image_thumbnail(self, obj):
        return _render_image_badge(obj.image, obj.name, max_width=36, max_height=36)

    @admin.display(description='Current Image Preview')
    def image_preview(self, obj):
        if not obj:
            return 'Upload a JPG, PNG, or WEBP category image above (optional).'
        return _render_image_badge(
            obj.image,
            obj.name,
            max_width=160,
            max_height=120,
            empty_text='Upload a JPG, PNG, or WEBP category image above (optional).',
        )


class GeneralRepairPriceAdminForm(forms.ModelForm):
    class Meta:
        model = GeneralRepairPrice
        fields = (
            'repair_category',
            'device_type',
            'price_type',
            'price',
            'part_quality',
            'estimated_duration_minutes',
            'warranty_days',
            'description',
            'is_available',
        )


@admin.register(GeneralRepairPrice)
class GeneralRepairPriceAdmin(admin.ModelAdmin):
    form = GeneralRepairPriceAdminForm
    list_display = (
        'repair_category',
        'device_type_display',
        'price_type',
        'price',
        'part_quality',
        'is_available',
        'updated_at',
    )
    list_editable = ('price_type', 'price', 'is_available')
    list_filter = (
        'price_type',
        'is_available',
        'device_type',
        'part_quality',
        'repair_category',
    )
    search_fields = ('repair_category__name', 'description')
    list_select_related = ('repair_category',)
    autocomplete_fields = ('repair_category',)
    readonly_fields = ('pricing_policy_guide', 'created_at', 'updated_at')
    fieldsets = (
        (
            'Pricing Priority Rule',
            {
                'fields': ('pricing_policy_guide',),
            },
        ),
        (
            'Category & Device Scope',
            {
                'fields': ('repair_category', 'device_type', 'is_available'),
            },
        ),
        (
            'General / Starting Pricing',
            {
                'fields': (
                    'price_type',
                    'price',
                    'part_quality',
                    'estimated_duration_minutes',
                    'warranty_days',
                    'description',
                ),
            },
        ),
        (
            'Audit Timestamps',
            {
                'classes': ('collapse',),
                'fields': ('created_at', 'updated_at'),
            },
        ),
    )

    @admin.display(description='Device Type', ordering='device_type')
    def device_type_display(self, obj):
        return obj.get_device_type_display() if obj.device_type else 'All Device Types'

    @admin.display(description='How General Pricing Works')
    def pricing_policy_guide(self, _obj):
        return (
            'Fallback rule: Model-specific pricing (ModelRepairPrice) always takes priority. '
            'General pricing is used only when a device model has no active model-specific price.'
        )


class ModelRepairPriceAdminForm(forms.ModelForm):
    class Meta:
        model = ModelRepairPrice
        fields = (
            'device_model',
            'repair_category',
            'price_type',
            'price',
            'part_quality',
            'estimated_duration_minutes',
            'warranty_days',
            'description',
            'is_available',
        )


@admin.register(ModelRepairPrice)
class ModelRepairPriceAdmin(admin.ModelAdmin):
    form = ModelRepairPriceAdminForm
    list_display = (
        'brand_name',
        'device_model',
        'repair_category',
        'price_type',
        'price',
        'part_quality',
        'is_available',
        'updated_at',
    )
    list_editable = ('price_type', 'price', 'is_available')
    list_filter = (
        'is_available',
        'price_type',
        'part_quality',
        'device_model__brand',
        'repair_category',
    )
    search_fields = (
        'device_model__name',
        'device_model__brand__name',
        'repair_category__name',
        'description',
    )
    list_select_related = ('device_model', 'device_model__brand', 'repair_category')
    autocomplete_fields = ('device_model', 'repair_category')
    readonly_fields = ('pricing_policy_guide', 'created_at', 'updated_at')
    fieldsets = (
        (
            'Pricing Priority Rule',
            {
                'fields': ('pricing_policy_guide',),
            },
        ),
        (
            'Device Model & Repair Category',
            {
                'fields': ('device_model', 'repair_category', 'is_available'),
            },
        ),
        (
            'Model-Specific Pricing & Terms',
            {
                'fields': (
                    'price_type',
                    'price',
                    'part_quality',
                    'estimated_duration_minutes',
                    'warranty_days',
                    'description',
                ),
            },
        ),
        (
            'Audit Timestamps',
            {
                'classes': ('collapse',),
                'fields': ('created_at', 'updated_at'),
            },
        ),
    )

    @admin.display(description='Brand', ordering='device_model__brand__name')
    def brand_name(self, obj):
        return obj.device_model.brand.name

    @admin.display(description='How Model Pricing Works')
    def pricing_policy_guide(self, _obj):
        return (
            'Model-specific prices override General Repair Prices. Only one active (available) record '
            'is allowed per Device Model + Repair Category; set older entries unavailable to preserve history.'
        )


@admin.register(RepairScheduleConfig)
class RepairScheduleConfigAdmin(admin.ModelAdmin):
    list_display = (
        'label',
        'slot_duration_minutes',
        'max_bookings_per_slot',
        'booking_window_days',
        'is_active',
        'updated_at',
    )
    list_filter = ('is_active',)
    search_fields = ('label',)
    readonly_fields = ('created_at', 'updated_at')


@admin.register(RepairWeeklyHours)
class RepairWeeklyHoursAdmin(admin.ModelAdmin):
    list_display = (
        'weekday_label',
        'is_open',
        'opening_time',
        'closing_time',
        'slot_duration_minutes',
        'max_bookings_per_slot',
        'updated_at',
    )
    list_editable = ('is_open', 'opening_time', 'closing_time')
    list_filter = ('is_open', 'weekday')
    ordering = ('weekday',)
    readonly_fields = ('created_at', 'updated_at')

    @admin.display(description='Weekday', ordering='weekday')
    def weekday_label(self, obj):
        return obj.get_weekday_display()


@admin.register(RepairClosedDate)
class RepairClosedDateAdmin(admin.ModelAdmin):
    list_display = ('date', 'reason', 'is_active', 'updated_at')
    list_editable = ('is_active',)
    list_filter = ('is_active', 'date')
    search_fields = ('reason',)
    ordering = ('date',)
    readonly_fields = ('created_at', 'updated_at')


class RepairNotificationLogInline(admin.TabularInline):
    model = RepairNotificationLog
    extra = 0
    fields = (
        'created_at',
        'audience',
        'event_type',
        'recipient_email',
        'status',
        'attempt_count',
        'sent_at',
        'last_error',
    )
    readonly_fields = fields
    can_delete = False
    ordering = ('-created_at', '-id')
    show_change_link = True

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class RepairAppointmentAdminForm(forms.ModelForm):
    class Meta:
        model = RepairAppointment
        fields = ('status', 'cancellation_reason', 'admin_notes')
        labels = {
            'status': 'Appointment Status (Select Next Step)',
            'admin_notes': 'Internal Staff Notes (Never Sent to Customer)',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk and 'status' in self.fields:
            current = self.instance.status
            allowed_codes = [current]
            for next_code in get_allowed_next_appointment_statuses(self.instance):
                if next_code not in allowed_codes:
                    allowed_codes.append(next_code)
            self.fields['status'].choices = [
                (code, RepairAppointment.AppointmentStatus(code).label)
                for code in allowed_codes
            ]

    def clean(self):
        cleaned = super().clean()
        if self.instance and self.instance.pk:
            original = RepairAppointment.objects.get(pk=self.instance.pk)
            new_status = cleaned.get('status')
            if new_status:
                try:
                    validate_appointment_status_transition(original, new_status)
                except DjangoValidationError as exc:
                    self.add_error('status', exc)
        return cleaned


def _bulk_transition_appointments(modeladmin, request, queryset, *, target_status):
    updated = 0
    for appt in queryset:
        try:
            if appt.status == target_status:
                continue
            transition_appointment_status(
                appt,
                target_status,
                actor=request.user,
            )
            updated += 1
        except DjangoValidationError as exc:
            modeladmin.message_user(
                request,
                f'{appt.reference_number}: {"; ".join(exc.messages)}',
                level=messages.ERROR,
            )
    if updated:
        label = RepairAppointment.AppointmentStatus(target_status).label
        modeladmin.message_user(
            request,
            f'Updated {updated} appointment(s) to {label}. Customer notifications queued cleanly.',
            level=messages.SUCCESS,
        )


@admin.action(description='Confirm selected Pending appointment(s)')
def confirm_selected_appointments(modeladmin, request, queryset):
    _bulk_transition_appointments(
        modeladmin,
        request,
        queryset,
        target_status=RepairAppointment.AppointmentStatus.CONFIRMED,
    )


@admin.action(description='Mark selected Confirmed appointment(s) Completed')
def complete_selected_appointments(modeladmin, request, queryset):
    _bulk_transition_appointments(
        modeladmin,
        request,
        queryset,
        target_status=RepairAppointment.AppointmentStatus.COMPLETED,
    )


@admin.action(description='Retry failed email notifications for selected appointment(s)')
def retry_appointment_notifications_action(modeladmin, request, queryset):
    logs = (
        RepairNotificationLog.objects
        .filter(appointment__in=queryset)
        .filter(get_retryable_repair_notification_q())
        .order_by('id')
    )
    retried_sent = 0
    still_failed = 0
    for log_obj in logs:
        res = retry_repair_notification_log(log_obj.id)
        if res.get('sent'):
            retried_sent += 1
        elif res.get('reason') == 'failed':
            still_failed += 1
    modeladmin.message_user(
        request,
        f'Retried failed appointment notification(s): {retried_sent} sent, {still_failed} still failing.',
        level=messages.WARNING if still_failed else messages.SUCCESS,
    )


@admin.register(RepairAppointment)
class RepairAppointmentAdmin(admin.ModelAdmin):
    form = RepairAppointmentAdminForm
    list_display = (
        'reference_number',
        'customer_contact',
        'appointment_date',
        'slot_window',
        'device_summary',
        'repair_category_name_snapshot',
        'price_snapshot_display',
        'status_badge',
        'notification_delivery_badge',
        'created_at',
    )
    list_filter = (
        'status',
        'appointment_date',
        'device_model__brand',
        'repair_category',
        'price_type',
    )
    search_fields = (
        'reference_number',
        'customer__email',
        'customer__mobile_number',
        'customer__user__first_name',
        'customer__user__last_name',
        'brand_name_snapshot',
        'device_model_name_snapshot',
        'repair_category_name_snapshot',
        'issue_description',
    )
    list_select_related = (
        'customer',
        'customer__user',
        'device_model',
        'device_model__brand',
        'repair_category',
    )
    ordering = ('-created_at', '-id')
    actions = [
        confirm_selected_appointments,
        complete_selected_appointments,
        retry_appointment_notifications_action,
    ]
    readonly_fields = (
        'appointment_workflow_guide',
        'reference_number',
        'customer_summary_display',
        'customer',
        'device_model',
        'repair_category',
        'brand_name_snapshot',
        'device_model_name_snapshot',
        'repair_category_name_snapshot',
        'issue_description',
        'appointment_date',
        'start_time',
        'end_time',
        'allowed_next_statuses',
        'price_type',
        'quoted_price',
        'pricing_source',
        'pricing_description',
        'estimated_duration_minutes',
        'warranty_days',
        'part_quality',
        'cancelled_at',
        'cancelled_by',
        'created_at',
        'updated_at',
    )
    fieldsets = (
        (
            'Repair Desk Workflow Guide',
            {
                'fields': (
                    'appointment_workflow_guide',
                    'customer_summary_display',
                ),
            },
        ),
        (
            'Appointment Summary & Lifecycle',
            {
                'fields': (
                    'reference_number',
                    'customer',
                    'appointment_date',
                    'start_time',
                    'end_time',
                    'status',
                    'allowed_next_statuses',
                ),
            },
        ),
        (
            'Device & Customer Reported Issue',
            {
                'fields': (
                    'brand_name_snapshot',
                    'device_model',
                    'device_model_name_snapshot',
                    'repair_category',
                    'repair_category_name_snapshot',
                    'issue_description',
                ),
            },
        ),
        (
            'Immutable Price Snapshot (At Booking Time)',
            {
                'fields': (
                    'price_type',
                    'quoted_price',
                    'pricing_source',
                    'pricing_description',
                    'estimated_duration_minutes',
                    'warranty_days',
                    'part_quality',
                ),
            },
        ),
        (
            'Cancellation & Internal Staff Notes',
            {
                'fields': (
                    'cancellation_reason',
                    'cancelled_at',
                    'cancelled_by',
                    'admin_notes',
                    'created_at',
                    'updated_at',
                ),
            },
        ),
    )
    inlines = [RepairNotificationLogInline]

    @admin.display(description='Customer')
    def customer_contact(self, obj):
        if obj.customer_id:
            return obj.customer.email or obj.customer.mobile_number or f'Customer#{obj.customer_id}'
        return '—'

    @admin.display(description='Customer Details')
    def customer_summary_display(self, obj):
        if not obj.customer_id:
            return '—'
        parts = []
        full_name = (obj.customer.user.get_full_name() or '').strip() if obj.customer.user_id else ''
        if full_name:
            parts.append(full_name)
        if obj.customer.email:
            parts.append(f'Verified Email: {obj.customer.email}')
        if obj.customer.mobile_number:
            parts.append(f'Mobile: +91 {obj.customer.mobile_number}')
        return ' · '.join(parts) or f'Customer#{obj.customer_id}'

    @admin.display(description='Device', ordering='device_model_name_snapshot')
    def device_summary(self, obj):
        return f'{obj.brand_name_snapshot} {obj.device_model_name_snapshot}'.strip()

    @admin.display(description='Time Slot (IST)', ordering='start_time')
    def slot_window(self, obj):
        return f'{obj.start_time.strftime("%I:%M %p")} - {obj.end_time.strftime("%I:%M %p")}'

    @admin.display(description='Quoted Price')
    def price_snapshot_display(self, obj):
        if obj.quoted_price is not None:
            return f'{obj.get_price_type_display()}: ₹{obj.quoted_price:,.2f}'
        return obj.get_price_type_display()

    @admin.display(description='Status', ordering='status')
    def status_badge(self, obj):
        colors = {
            RepairAppointment.AppointmentStatus.PENDING: '#8f5714',
            RepairAppointment.AppointmentStatus.CONFIRMED: '#0F5C4D',
            RepairAppointment.AppointmentStatus.COMPLETED: '#2d6a4f',
            RepairAppointment.AppointmentStatus.CANCELLED: '#a94442',
            RepairAppointment.AppointmentStatus.NO_SHOW: '#9b2c2c',
        }
        return format_html(
            '<span style="color:{};font-weight:600;">{}</span>',
            colors.get(obj.status, '#1c1f1e'),
            obj.get_status_display(),
        )

    @admin.display(description='Emails')
    def notification_delivery_badge(self, obj):
        statuses = [log.status for log in obj.notification_logs.all()]
        if not statuses:
            return '—'
        failed = sum(1 for s in statuses if s == RepairNotificationLog.DeliveryStatus.FAILED)
        sent = sum(1 for s in statuses if s == RepairNotificationLog.DeliveryStatus.SENT)
        if failed:
            return format_html(
                '<span style="color:#a94442;font-weight:600;">{} failed ({} sent)</span>',
                failed,
                sent,
            )
        if sent == len(statuses):
            return format_html('<span style="color:#2d6a4f;font-weight:600;">{} sent</span>', sent)
        return f'{sent}/{len(statuses)} sent'

    @admin.display(description='Allowed Next Statuses')
    def allowed_next_statuses(self, obj):
        next_codes = get_allowed_next_appointment_statuses(obj)
        if not next_codes:
            return 'None (terminal state)'
        return ', '.join(
            RepairAppointment.AppointmentStatus(code).label for code in next_codes
        )

    @admin.display(description='Next Step Guide')
    def appointment_workflow_guide(self, obj):
        next_codes = get_allowed_next_appointment_statuses(obj)
        if not next_codes:
            return f'Appointment is in terminal state ({obj.get_status_display()}).'
        next_labels = ', '.join(
            RepairAppointment.AppointmentStatus(code).label for code in next_codes
        )
        return format_html(
            'Allowed next status transitions: <strong>{}</strong>. Saving a status change automatically '
            'queues a customer email notification (internal staff notes are never included).',
            next_labels,
        )

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related('notification_logs')

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        if change and obj.pk:
            original_status = (
                RepairAppointment.objects
                .values_list('status', flat=True)
                .get(pk=obj.pk)
            )
            new_status = form.cleaned_data.get('status', original_status)
            cleaned_cancel_reason = (form.cleaned_data.get('cancellation_reason') or '').strip()
            cleaned_admin_notes = (form.cleaned_data.get('admin_notes') or '').strip()

            if new_status != original_status:
                try:
                    transition_appointment_status(
                        obj,
                        new_status,
                        actor=request.user,
                        reason=cleaned_cancel_reason,
                    )
                except DjangoValidationError as exc:
                    msg = exc.messages[0] if getattr(exc, 'messages', None) else str(exc)
                    messages.error(request, msg)
                    return

            RepairAppointment.objects.filter(pk=obj.pk).update(
                cancellation_reason=cleaned_cancel_reason,
                admin_notes=cleaned_admin_notes,
            )


@admin.register(RepairNotificationLog)
class RepairNotificationLogAdmin(admin.ModelAdmin):
    list_display = (
        'appointment_reference',
        'audience',
        'event_type',
        'recipient_email',
        'status_badge',
        'attempt_count',
        'sent_at',
        'created_at',
    )
    list_filter = ('status', 'audience', 'event_type', 'created_at')
    search_fields = ('appointment__reference_number', 'recipient_email', 'idempotency_key', 'subject')
    list_select_related = ('appointment',)
    ordering = ('-created_at', '-id')
    actions = ['retry_selected_failed_notifications']
    readonly_fields = (
        'appointment',
        'audience',
        'event_type',
        'recipient_email',
        'idempotency_key',
        'status',
        'subject',
        'context_flags',
        'attempt_count',
        'last_error',
        'last_attempt_at',
        'sent_at',
        'created_at',
        'updated_at',
    )

    @admin.display(description='Appointment', ordering='appointment__reference_number')
    def appointment_reference(self, obj):
        return obj.appointment.reference_number

    @admin.display(description='Delivery Status', ordering='status')
    def status_badge(self, obj):
        colors = {
            RepairNotificationLog.DeliveryStatus.SENT: '#2d6a4f',
            RepairNotificationLog.DeliveryStatus.FAILED: '#a94442',
            RepairNotificationLog.DeliveryStatus.PENDING: '#8f5714',
            RepairNotificationLog.DeliveryStatus.SENDING: '#0F5C4D',
        }
        return format_html(
            '<span style="color:{};font-weight:600;">{}</span>',
            colors.get(obj.status, '#1c1f1e'),
            obj.get_status_display(),
        )

    @admin.action(description='Retry selected failed notification(s)')
    def retry_selected_failed_notifications(self, request, queryset):
        failed_logs = queryset.filter(get_retryable_repair_notification_q()).order_by('id')
        sent_count = 0
        failed_count = 0
        for log_obj in failed_logs:
            res = retry_repair_notification_log(log_obj.id)
            if res.get('sent'):
                sent_count += 1
            elif res.get('reason') == 'failed':
                failed_count += 1
        self.message_user(
            request,
            f'Retried selected notification(s): {sent_count} sent, {failed_count} still failing.',
            level=messages.WARNING if failed_count else messages.SUCCESS,
        )

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related('notification_logs')

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
