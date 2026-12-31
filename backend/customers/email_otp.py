import urllib.error  # noqa: F401 - preserved for backward-compatible test monkeypatching
import urllib.request  # noqa: F401 - preserved for backward-compatible test monkeypatching

from notifications.email_providers import (
    BaseEmailProvider,
    BrevoEmailProvider,
    ConsoleEmailProvider,
    EmailDeliveryError,
    EmailProviderNotConfiguredError,
    EmailProviderPermanentError,
    EmailProviderTransientError,
    EmailProviderUncertainOutcomeError,
    EmailSendResult,
    GoogleAppsScriptEmailProvider,
    InMemoryEmailProvider,
    UnconfiguredProductionEmailProvider,
    get_email_provider,
)

# Backward-compatible aliases preserved for existing customer/order/payment/repair imports & tests.
BaseEmailOTPProvider = BaseEmailProvider
ConsoleEmailOTPProvider = ConsoleEmailProvider
InMemoryEmailOTPProvider = InMemoryEmailProvider
UnconfiguredProductionEmailOTPProvider = UnconfiguredProductionEmailProvider
GoogleAppsScriptEmailOTPProvider = GoogleAppsScriptEmailProvider
get_email_otp_provider = get_email_provider

__all__ = [
    'BaseEmailProvider',
    'BaseEmailOTPProvider',
    'BrevoEmailProvider',
    'ConsoleEmailProvider',
    'ConsoleEmailOTPProvider',
    'EmailDeliveryError',
    'EmailProviderNotConfiguredError',
    'EmailProviderPermanentError',
    'EmailProviderTransientError',
    'EmailProviderUncertainOutcomeError',
    'EmailSendResult',
    'GoogleAppsScriptEmailProvider',
    'GoogleAppsScriptEmailOTPProvider',
    'InMemoryEmailProvider',
    'InMemoryEmailOTPProvider',
    'UnconfiguredProductionEmailProvider',
    'UnconfiguredProductionEmailOTPProvider',
    'get_email_provider',
    'get_email_otp_provider',
]
