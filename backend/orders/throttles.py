from rest_framework.throttling import SimpleRateThrottle
from customers.security import get_authenticated_customer


class OrderCreateCustomerRateThrottle(SimpleRateThrottle):
    """Throttle POST /api/orders/ per authenticated customer account."""

    scope = 'order_create'

    def get_cache_key(self, request, view):
        customer = get_authenticated_customer(request)
        if customer is None:
            return None
        return self.cache_format % {
            'scope': self.scope,
            'ident': f'customer-{customer.pk}',
        }


class OrderCreateIPRateThrottle(SimpleRateThrottle):
    """Throttle POST /api/orders/ per client IP regardless of account state."""

    scope = 'order_create_ip'

    def get_cache_key(self, request, view):
        ident = self.get_ident(request)
        if not ident:
            return None
        return self.cache_format % {
            'scope': self.scope,
            'ident': ident,
        }
