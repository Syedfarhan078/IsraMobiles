from django.contrib import admin
from .models import Customer, CustomerGoogleIdentity, EmailOTP, PhoneOTP


@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display = (
        'email',
        'is_email_verified',
        'mobile_number',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_filter = ('is_email_verified', 'is_active', 'created_at')
    search_fields = ('email', 'mobile_number')
    readonly_fields = (
        'user',
        'is_email_verified',
        'email_verified_at',
        'created_at',
        'updated_at',
    )


@admin.register(CustomerGoogleIdentity)
class CustomerGoogleIdentityAdmin(admin.ModelAdmin):
    list_display = (
        'customer',
        'provider',
        'email_at_linking',
        'created_at',
        'updated_at',
    )
    list_filter = ('provider', 'created_at')
    search_fields = ('customer__email', 'email_at_linking', 'provider_subject')
    list_select_related = ('customer',)
    readonly_fields = (
        'customer',
        'provider',
        'provider_subject',
        'email_at_linking',
        'created_at',
        'updated_at',
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(EmailOTP)
class EmailOTPAdmin(admin.ModelAdmin):
    list_display = (
        'email',
        'attempt_count',
        'max_attempts',
        'is_used',
        'is_invalidated',
        'expires_at',
        'created_at',
    )
    list_filter = ('is_used', 'is_invalidated', 'created_at')
    search_fields = ('email',)
    readonly_fields = (
        'email',
        'attempt_count',
        'max_attempts',
        'is_used',
        'is_invalidated',
        'used_at',
        'expires_at',
        'requested_ip',
        'created_at',
    )
    exclude = ('otp_hash',)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(PhoneOTP)
class PhoneOTPAdmin(admin.ModelAdmin):
    list_display = (
        'mobile_number',
        'attempt_count',
        'max_attempts',
        'is_used',
        'is_invalidated',
        'expires_at',
        'created_at',
    )
    list_filter = ('is_used', 'is_invalidated', 'created_at')
    search_fields = ('mobile_number',)
    readonly_fields = (
        'mobile_number',
        'attempt_count',
        'max_attempts',
        'is_used',
        'is_invalidated',
        'used_at',
        'expires_at',
        'requested_ip',
        'created_at',
    )
    exclude = ('otp_hash',)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
