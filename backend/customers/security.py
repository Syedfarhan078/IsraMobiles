from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import BasePermission
from rest_framework.throttling import SimpleRateThrottle


class CustomerSessionAuthentication(SessionAuthentication):
    """Session auth enforcing CSRF while returning 401 when unauthenticated."""

    def authenticate_header(self, request):
        return 'Session'


def get_authenticated_customer(request):
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated or not user.is_active:
        return None

    customer = getattr(user, 'customer', None)
    if customer is None or not customer.is_active:
        return None

    return customer


class IsActiveCustomer(BasePermission):
    message = 'Authentication is required.'

    def has_permission(self, request, view):
        return get_authenticated_customer(request) is not None


class _CustomerScopeRateThrottle(SimpleRateThrottle):
    """Enforces DRF throttling directly against each class's declared `scope`."""

    def get_cache_key(self, request, view):
        if request.user and request.user.is_authenticated:
            ident = request.user.pk
        else:
            ident = self.get_ident(request)
        return self.cache_format % {
            'scope': self.scope,
            'ident': ident,
        }


class OTPRequestRateThrottle(_CustomerScopeRateThrottle):
    scope = 'otp_request'


class OTPVerifyRateThrottle(_CustomerScopeRateThrottle):
    scope = 'otp_verify'


class GoogleAuthRateThrottle(_CustomerScopeRateThrottle):
    scope = 'google_auth'


class GoogleLinkRateThrottle(_CustomerScopeRateThrottle):
    scope = 'google_link'
