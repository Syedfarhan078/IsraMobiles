import hashlib
import logging
import os

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, connection, transaction
from django.utils import timezone
from google.auth.exceptions import GoogleAuthError as GoogleLibraryAuthError
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token

from .models import Customer, CustomerGoogleIdentity

logger = logging.getLogger(__name__)

ALLOWED_GOOGLE_ISSUERS = (
    'accounts.google.com',
    'https://accounts.google.com',
)
MAX_GOOGLE_CREDENTIAL_LENGTH = 16384


class GoogleAuthError(Exception):
    def __init__(self, message, status_code=400, code='google_auth_error'):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


class GoogleAuthNotConfiguredError(GoogleAuthError):
    def __init__(self, message='Google Sign-In is currently unavailable.'):
        super().__init__(message, status_code=503, code='google_not_configured')


class GoogleTokenVerificationError(GoogleAuthError):
    def __init__(self, message='Invalid or expired Google credential. Please try again.'):
        super().__init__(message, status_code=401, code='invalid_google_token')


class GoogleAccountLinkingRequiredError(GoogleAuthError):
    def __init__(
        self,
        message=(
            'An account with this email already exists. Sign in with Email OTP first, '
            'then link your Google account from My Account.'
        ),
    ):
        super().__init__(message, status_code=409, code='google_link_required')


class GoogleIdentityConflictError(GoogleAuthError):
    def __init__(self, message, code='google_identity_conflict'):
        super().__init__(message, status_code=409, code=code)


def get_google_oauth_client_id() -> str:
    if hasattr(settings, 'GOOGLE_OAUTH_CLIENT_ID'):
        raw = getattr(settings, 'GOOGLE_OAUTH_CLIENT_ID')
    else:
        raw = os.getenv('GOOGLE_OAUTH_CLIENT_ID', '')
    return str(raw or '').strip().strip('"').strip("'").strip()


def _advisory_lock_key(key: str) -> None:
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT pg_advisory_xact_lock(hashtext(%s))',
                [key],
            )


def _create_google_customer(*, email: str, name: str, sub: str) -> Customer:
    User = get_user_model()
    digest = hashlib.sha256(email.encode('utf-8')).hexdigest()[:16]
    base_username = f'cust_{digest}'
    username = base_username
    suffix = 1
    while User.objects.filter(username=username).exists():
        username = f'{base_username}_{suffix}'
        suffix += 1

    now = timezone.now()
    user = User(
        username=username,
        email=email,
        first_name=(name or '')[:150],
        is_active=True,
    )
    user.set_unusable_password()
    user.save()

    customer = Customer.objects.create(
        user=user,
        email=email,
        is_email_verified=True,
        email_verified_at=now,
        mobile_number=None,
        is_active=True,
    )
    CustomerGoogleIdentity.objects.create(
        customer=customer,
        provider=CustomerGoogleIdentity.Provider.GOOGLE,
        provider_subject=sub,
        email_at_linking=email,
    )
    return customer


def verify_google_id_token(credential: str) -> dict:
    """
    Cryptographically verify a Google Identity Services ID token (`credential`)
    against GOOGLE_OAUTH_CLIENT_ID and validate required security claims.
    Never logs raw tokens and never trusts frontend-supplied profile fields.
    """
    client_id = get_google_oauth_client_id()
    if not client_id:
        logger.warning('Google Sign-In rejected: GOOGLE_OAUTH_CLIENT_ID is not configured.')
        raise GoogleAuthNotConfiguredError('Google Sign-In is currently unavailable.')

    raw_token = str(credential or '').strip()
    if not raw_token or len(raw_token) > MAX_GOOGLE_CREDENTIAL_LENGTH:
        raise GoogleTokenVerificationError()

    try:
        claims = google_id_token.verify_oauth2_token(
            raw_token,
            google_requests.Request(),
            audience=client_id,
        )
    except (ValueError, GoogleLibraryAuthError) as exc:
        logger.warning('Google ID token verification failed (%s).', type(exc).__name__)
        raise GoogleTokenVerificationError() from None
    except Exception as exc:
        logger.error(
            'Unexpected Google token verification error (%s).',
            type(exc).__name__,
        )
        raise GoogleTokenVerificationError() from None

    if not isinstance(claims, dict):
        raise GoogleTokenVerificationError()

    issuer = str(claims.get('iss') or '').strip()
    if issuer not in ALLOWED_GOOGLE_ISSUERS:
        logger.warning('Google ID token rejected due to unexpected issuer.')
        raise GoogleTokenVerificationError()

    audience = claims.get('aud')
    if isinstance(audience, list):
        valid_audience = client_id in [str(item or '').strip() for item in audience]
    else:
        valid_audience = str(audience or '').strip() == client_id
    if not valid_audience:
        logger.warning('Google ID token rejected due to audience mismatch.')
        raise GoogleTokenVerificationError()

    exp_raw = claims.get('exp')
    try:
        exp_ts = float(exp_raw)
    except (TypeError, ValueError):
        raise GoogleTokenVerificationError() from None
    if exp_ts <= timezone.now().timestamp():
        raise GoogleTokenVerificationError()

    subject = str(claims.get('sub') or '').strip()
    if not subject or len(subject) > 255:
        logger.warning('Google ID token missing valid sub claim.')
        raise GoogleTokenVerificationError()

    email_verified = claims.get('email_verified')
    if not isinstance(email_verified, bool) or email_verified is not True:
        logger.warning('Google ID token rejected because email_verified is not true.')
        raise GoogleTokenVerificationError(
            'Your Google account email must be verified to sign in.'
        )

    email = str(claims.get('email') or '').strip().lower()
    if not email or len(email) > 254 or '.' not in email.split('@', 1)[-1]:
        raise GoogleTokenVerificationError()
    try:
        validate_email(email)
    except DjangoValidationError:
        raise GoogleTokenVerificationError() from None

    display_name = ' '.join(str(claims.get('name') or '').split())[:150]

    return {
        'sub': subject,
        'email': email,
        'name': display_name,
        'email_verified': True,
    }


def authenticate_with_google(credential: str) -> tuple[Customer, bool]:
    """
    Authenticate an existing Google-linked customer or create a new customer account.
    Never auto-links/merges an existing unlinked Email OTP customer based only on email.
    """
    verified = verify_google_id_token(credential)
    sub = verified['sub']
    email = verified['email']

    with transaction.atomic():
        _advisory_lock_key(f'google_sub:{sub}')
        _advisory_lock_key(f'customer_email:{email}')

        existing_identity = (
            CustomerGoogleIdentity.objects
            .select_for_update()
            .select_related('customer', 'customer__user')
            .filter(
                provider=CustomerGoogleIdentity.Provider.GOOGLE,
                provider_subject=sub,
            )
            .first()
        )
        if existing_identity is not None:
            customer = existing_identity.customer
            if not customer.is_active or not customer.user.is_active:
                raise GoogleAuthError(
                    'This customer account is inactive.',
                    status_code=403,
                    code='account_inactive',
                )
            if (
                customer.email
                and customer.email.strip().lower() == email
                and not customer.is_email_verified
            ):
                customer.is_email_verified = True
                customer.email_verified_at = customer.email_verified_at or timezone.now()
                customer.save(
                    update_fields=['is_email_verified', 'email_verified_at', 'updated_at']
                )
            return customer, False

        existing_customer = (
            Customer.objects
            .select_for_update()
            .select_related('user')
            .filter(email__iexact=email)
            .first()
        )
        if existing_customer is not None:
            raise GoogleAccountLinkingRequiredError()

        try:
            with transaction.atomic():
                customer = _create_google_customer(
                    email=email,
                    name=verified['name'],
                    sub=sub,
                )
                return customer, True
        except IntegrityError:
            race_identity = (
                CustomerGoogleIdentity.objects
                .select_related('customer', 'customer__user')
                .filter(
                    provider=CustomerGoogleIdentity.Provider.GOOGLE,
                    provider_subject=sub,
                )
                .first()
            )
            if race_identity is not None:
                customer = race_identity.customer
                if not customer.is_active or not customer.user.is_active:
                    raise GoogleAuthError(
                        'This customer account is inactive.',
                        status_code=403,
                        code='account_inactive',
                    )
                return customer, False
            if Customer.objects.filter(email__iexact=email).exists():
                raise GoogleAccountLinkingRequiredError() from None
            raise GoogleIdentityConflictError(
                'Unable to complete Google sign-in right now. Please try again.'
            ) from None


def link_google_account_to_customer(customer: Customer, credential: str) -> CustomerGoogleIdentity:
    """
    Explicitly link a Google identity (`sub`) to an already-authenticated customer
    after verifying the fresh Google ID token and confirming exact verified-email match.
    """
    verified = verify_google_id_token(credential)
    sub = verified['sub']
    email = verified['email']

    with transaction.atomic():
        _advisory_lock_key(f'google_sub:{sub}')
        _advisory_lock_key(f'customer_pk:{customer.pk}')

        locked_customer = (
            Customer.objects
            .select_for_update()
            .select_related('user')
            .get(pk=customer.pk)
        )
        if not locked_customer.is_active or not locked_customer.user.is_active:
            raise GoogleAuthError(
                'This customer account is inactive.',
                status_code=403,
                code='account_inactive',
            )

        verified_account_email = locked_customer.get_verified_email()
        if not verified_account_email:
            raise GoogleAuthError(
                'Please verify your account email address via OTP before linking Google Sign-In.',
                status_code=400,
                code='verified_email_required',
            )

        if email != verified_account_email:
            raise GoogleAuthError(
                'The Google account email must match your verified ISRA MOBILES email address.',
                status_code=400,
                code='email_mismatch',
            )

        existing_by_sub = (
            CustomerGoogleIdentity.objects
            .select_for_update()
            .filter(
                provider=CustomerGoogleIdentity.Provider.GOOGLE,
                provider_subject=sub,
            )
            .first()
        )
        if existing_by_sub is not None:
            if existing_by_sub.customer_id == locked_customer.id:
                return existing_by_sub
            raise GoogleIdentityConflictError(
                'This Google account cannot be linked because it is already connected to another profile.',
                code='google_already_linked',
            )

        existing_for_customer = (
            CustomerGoogleIdentity.objects
            .select_for_update()
            .filter(
                customer=locked_customer,
                provider=CustomerGoogleIdentity.Provider.GOOGLE,
            )
            .first()
        )
        if existing_for_customer is not None:
            raise GoogleIdentityConflictError(
                'A Google account is already linked to your profile.',
                code='customer_already_linked',
            )

        try:
            with transaction.atomic():
                identity = CustomerGoogleIdentity.objects.create(
                    customer=locked_customer,
                    provider=CustomerGoogleIdentity.Provider.GOOGLE,
                    provider_subject=sub,
                    email_at_linking=email,
                )
        except IntegrityError:
            raise GoogleIdentityConflictError(
                'This Google account cannot be linked to your profile right now.',
                code='google_identity_conflict',
            ) from None

        if verified['name'] and not locked_customer.user.first_name.strip():
            locked_customer.user.first_name = verified['name']
            locked_customer.user.save(update_fields=['first_name'])

        return identity
