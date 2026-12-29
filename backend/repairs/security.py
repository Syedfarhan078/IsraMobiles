from rest_framework.throttling import SimpleRateThrottle


class _CustomerOrIPScopedRateThrottle(SimpleRateThrottle):
    """Throttle keyed per authenticated user (falling back to client IP)."""

    def get_cache_key(self, request, view):
        user = getattr(request, 'user', None)
        if user is not None and getattr(user, 'is_authenticated', False):
            ident = f'user:{user.pk}'
        else:
            ident = f'ip:{self.get_ident(request)}'
        return self.cache_format % {
            'scope': self.scope,
            'ident': ident,
        }


class RepairAppointmentCreateRateThrottle(_CustomerOrIPScopedRateThrottle):
    """Rate limit repair appointment booking creation requests."""

    scope = 'repair_booking'


class RepairAppointmentCancelRateThrottle(_CustomerOrIPScopedRateThrottle):
    """Rate limit customer repair appointment cancellation requests."""

    scope = 'repair_cancel'
