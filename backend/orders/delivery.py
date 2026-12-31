import re
from decimal import Decimal
from .models import DeliveryZone, Order, ServiceablePinCode

INDIAN_PIN_PATTERN = re.compile(r'^[1-9]\d{5}$')


def normalize_pin_code(raw_pin):
    return str(raw_pin or '').strip()


def is_valid_indian_pin(raw_pin):
    return bool(INDIAN_PIN_PATTERN.fullmatch(normalize_pin_code(raw_pin)))


def are_delivery_zones_configured():
    return ServiceablePinCode.objects.filter(
        is_active=True,
        zone__is_active=True,
    ).exists()


def calculate_delivery_quote(*, fulfilment_method, pin_code='', subtotal=Decimal('0.00')):
    """
    Server-authoritative delivery charge and serviceability calculator.
    Never invents prices or thresholds; relies solely on Store Pickup (Rs. 0)
    or admin-configured DeliveryZone + ServiceablePinCode rows.
    """
    subtotal_dec = Decimal(subtotal or '0.00').quantize(Decimal('0.01'))

    if fulfilment_method == Order.FulfilmentMethod.STORE_PICKUP:
        return {
            'serviceable': True,
            'code': 'store_pickup_free',
            'message': 'Store Pickup has zero delivery charge.',
            'pin_code': '',
            'zone_name': 'Store Pickup',
            'zone_description': '',
            'estimated_delivery_text': '',
            'delivery_charge': Decimal('0.00'),
            'base_delivery_charge': Decimal('0.00'),
            'free_delivery_applied': False,
            'free_delivery_min_order': None,
            'delivery_zones_configured': are_delivery_zones_configured(),
            'snapshot': {
                'source': 'store_pickup',
                'zone_name': 'Store Pickup',
                'applied_delivery_charge': '0.00',
            },
        }

    cleaned_pin = normalize_pin_code(pin_code)
    zones_configured = are_delivery_zones_configured()

    if not cleaned_pin or not is_valid_indian_pin(cleaned_pin):
        return {
            'serviceable': False,
            'code': 'invalid_pin_code',
            'message': 'Enter a valid 6-digit Indian PIN code to check delivery availability and charges.',
            'pin_code': cleaned_pin,
            'zone_name': '',
            'zone_description': '',
            'estimated_delivery_text': '',
            'delivery_charge': None,
            'base_delivery_charge': None,
            'free_delivery_applied': False,
            'free_delivery_min_order': None,
            'delivery_zones_configured': zones_configured,
            'snapshot': {},
        }

    match = (
        ServiceablePinCode.objects
        .select_related('zone')
        .filter(
            pin_code=cleaned_pin,
            is_active=True,
            zone__is_active=True,
        )
        .first()
    )
    if match is None:
        if not zones_configured:
            return {
                'serviceable': False,
                'code': 'delivery_zones_not_configured',
                'message': (
                    'Home delivery service areas have not been configured yet by ISRA MOBILES. '
                    'Please select Store Pickup or contact our store.'
                ),
                'pin_code': cleaned_pin,
                'zone_name': '',
                'zone_description': '',
                'estimated_delivery_text': '',
                'delivery_charge': None,
                'base_delivery_charge': None,
                'free_delivery_applied': False,
                'free_delivery_min_order': None,
                'delivery_zones_configured': False,
                'snapshot': {},
            }

        return {
            'serviceable': False,
            'code': 'pin_not_serviceable',
            'message': (
                f'Home delivery is currently not available for PIN code {cleaned_pin}. '
                'Please verify your PIN code or choose Store Pickup.'
            ),
            'pin_code': cleaned_pin,
            'zone_name': '',
            'zone_description': '',
            'estimated_delivery_text': '',
            'delivery_charge': None,
            'base_delivery_charge': None,
            'free_delivery_applied': False,
            'free_delivery_min_order': None,
            'delivery_zones_configured': True,
            'snapshot': {},
        }

    zone = match.zone
    base_charge = Decimal(zone.delivery_charge).quantize(Decimal('0.01'))
    free_min = (
        Decimal(zone.free_delivery_min_order).quantize(Decimal('0.01'))
        if zone.free_delivery_min_order is not None
        else None
    )
    free_applied = bool(free_min is not None and subtotal_dec >= free_min)
    applied_charge = Decimal('0.00') if free_applied else base_charge

    if free_applied:
        msg = (
            f'Deliverable to {cleaned_pin} ({zone.name}) — Free delivery applied '
            f'(orders Rs. {free_min:.2f}+).'
        )
    elif applied_charge == Decimal('0.00'):
        msg = f'Deliverable to {cleaned_pin} ({zone.name}) — Free delivery.'
    else:
        msg = f'Deliverable to {cleaned_pin} ({zone.name}) — Delivery charge ₹{applied_charge:.2f}.'

    return {
        'serviceable': True,
        'code': 'serviceable',
        'message': msg,
        'pin_code': cleaned_pin,
        'zone_name': zone.name,
        'zone_description': zone.description or '',
        'estimated_delivery_text': zone.estimated_delivery_text or '',
        'delivery_charge': applied_charge,
        'base_delivery_charge': base_charge,
        'free_delivery_applied': free_applied,
        'free_delivery_min_order': free_min,
        'delivery_zones_configured': True,
        'snapshot': {
            'source': 'pin_code_zone',
            'zone_id': zone.id,
            'zone_name': zone.name,
            'pin_code': cleaned_pin,
            'locality_name': match.locality_name or '',
            'base_delivery_charge': f'{base_charge:.2f}',
            'free_delivery_min_order': f'{free_min:.2f}' if free_min is not None else None,
            'free_delivery_applied': free_applied,
            'applied_delivery_charge': f'{applied_charge:.2f}',
            'estimated_delivery_text': zone.estimated_delivery_text or '',
        },
    }
