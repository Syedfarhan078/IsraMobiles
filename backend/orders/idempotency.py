import hashlib
import hmac
import json
import re
from decimal import Decimal
from django.db import connection
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError


IDEMPOTENCY_KEY_PATTERN = re.compile(r'^[A-Za-z0-9._:-]{1,128}$')


class ConflictAPIException(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = 'Request conflict.'
    default_code = 'conflict'


def parse_idempotency_key(request):
    """Extract and validate an optional Idempotency-Key HTTP header."""
    headers = getattr(request, 'headers', None)
    raw_value = None
    has_header = False

    if headers is not None and 'Idempotency-Key' in headers:
        has_header = True
        raw_value = headers.get('Idempotency-Key')
    else:
        meta = getattr(request, 'META', None) or {}
        if 'HTTP_IDEMPOTENCY_KEY' in meta:
            has_header = True
            raw_value = meta.get('HTTP_IDEMPOTENCY_KEY')

    if not has_header:
        return None

    cleaned = str(raw_value or '').strip()
    if not cleaned:
        raise ValidationError({
            'idempotency_key': ['Idempotency-Key header cannot be blank.'],
        })
    if not IDEMPOTENCY_KEY_PATTERN.match(cleaned):
        raise ValidationError({
            'idempotency_key': [
                'Idempotency-Key header must contain 1 to 128 safe characters (A-Z, a-z, 0-9, ., _, :, -).'
            ],
        })
    return cleaned


def _decimal_str(value):
    if value is None:
        return None
    return str(Decimal(value).quantize(Decimal('0.01')))


def merge_order_item_requests(raw_items):
    """Combine duplicate variant entries cleanly while validating product & price consistency."""
    merged_items = {}
    for item in raw_items:
        variant_id = item['variant_id']
        product_id = item.get('product_id')
        qty = item['quantity']
        expected_unit_price = item.get('expected_unit_price')
        normalized_expected_price = (
            Decimal(expected_unit_price).quantize(Decimal('0.01'))
            if expected_unit_price is not None
            else None
        )

        if variant_id in merged_items:
            existing = merged_items[variant_id]
            if (
                product_id is not None
                and existing['product_id'] is not None
                and existing['product_id'] != product_id
            ):
                raise ValidationError({
                    'items': 'Conflicting product IDs provided for the same variant.'
                })
            if (
                normalized_expected_price is not None
                and existing['expected_unit_price'] is not None
                and existing['expected_unit_price'] != normalized_expected_price
            ):
                raise ValidationError({
                    'items': 'Conflicting expected unit prices provided for the same variant.'
                })
            existing['quantity'] += qty
            if existing['product_id'] is None:
                existing['product_id'] = product_id
            if existing['expected_unit_price'] is None:
                existing['expected_unit_price'] = normalized_expected_price
        else:
            merged_items[variant_id] = {
                'variant_id': variant_id,
                'product_id': product_id,
                'quantity': qty,
                'expected_unit_price': normalized_expected_price,
            }

    return dict(sorted(merged_items.items()))


def compute_order_request_hash(customer_id, validated_data, merged_items):
    """Build a deterministic SHA-256 fingerprint of the logical checkout request."""
    pickup_date = validated_data.get('pickup_date')
    pickup_time = validated_data.get('pickup_time')

    canonical_payload = {
        'customer_id': customer_id,
        'customer_name': validated_data['customer_name'],
        'customer_mobile': validated_data['customer_mobile'],
        'customer_email': validated_data['customer_email'],
        'fulfilment_method': validated_data['fulfilment_method'],
        'payment_method': validated_data['payment_method'],
        'building_details': validated_data['building_details'],
        'street_locality': validated_data['street_locality'],
        'area': validated_data['area'],
        'city': validated_data['city'],
        'state': validated_data['state'],
        'pin_code': validated_data['pin_code'],
        'delivery_instructions': validated_data['delivery_instructions'],
        'pickup_date': pickup_date.isoformat() if pickup_date is not None else None,
        'pickup_time': pickup_time.strftime('%H:%M:%S') if pickup_time is not None else None,
        'pickup_note': validated_data['pickup_note'],
        'expected_total': _decimal_str(validated_data.get('expected_total')),
        'items': [
            {
                'variant_id': variant_id,
                'product_id': entry['product_id'],
                'quantity': entry['quantity'],
                'expected_unit_price': _decimal_str(entry['expected_unit_price']),
            }
            for variant_id, entry in sorted(merged_items.items())
        ],
    }
    serialized = json.dumps(canonical_payload, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(serialized.encode('utf-8')).hexdigest()


def hashes_match(existing_hash, candidate_hash):
    if not existing_hash or not candidate_hash:
        return False
    return hmac.compare_digest(existing_hash, candidate_hash)


def acquire_idempotency_transaction_lock(customer_id, idempotency_key):
    """Serialize concurrent transactions for the same (customer, key) on PostgreSQL."""
    if not idempotency_key or connection.vendor != 'postgresql':
        return
    digest = hashlib.sha256(
        f'order_idempotency:{customer_id}:{idempotency_key}'.encode('utf-8')
    ).digest()
    signed_lock_id = int.from_bytes(digest[:8], byteorder='big', signed=True)
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_xact_lock(%s)', [signed_lock_id])
