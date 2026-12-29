import os
from PIL import Image, UnidentifiedImageError
from django.core.exceptions import ValidationError

MAX_REPAIR_IMAGE_SIZE_BYTES = 2 * 1024 * 1024  # 2 MB
ALLOWED_REPAIR_IMAGE_EXTENSIONS = {'jpg', 'jpeg', 'png', 'webp'}
ALLOWED_REPAIR_IMAGE_FORMATS = {'JPEG', 'PNG', 'WEBP'}


def validate_repair_image(value):
    """Validate uploaded repair catalogue images (extension, file size, and binary header)."""
    if not value:
        return

    # Existing committed remote/storage references without a newly attached upload file
    # should not be re-read on unrelated saves (e.g. CloudinaryMediaStorage.size == 0).
    if (
        hasattr(value, '_committed')
        and getattr(value, '_committed', False)
        and getattr(value, '_file', None) is None
    ):
        return

    filename = str(getattr(value, 'name', '') or '').strip()
    ext = os.path.splitext(filename)[1].lower().lstrip('.')
    if ext not in ALLOWED_REPAIR_IMAGE_EXTENSIONS:
        raise ValidationError(
            'Unsupported image format. Upload a JPG, JPEG, PNG, or WEBP image.'
        )

    size = getattr(value, 'size', None)
    if size is None or size <= 0:
        raise ValidationError('Uploaded image file is empty.')
    if size > MAX_REPAIR_IMAGE_SIZE_BYTES:
        max_mb = MAX_REPAIR_IMAGE_SIZE_BYTES // (1024 * 1024)
        raise ValidationError(
            f'Image file size must not exceed {max_mb} MB.'
        )

    stream = getattr(value, 'file', value)
    try:
        if hasattr(stream, 'seek'):
            stream.seek(0)
        with Image.open(stream) as img:
            img.verify()
            detected_format = (img.format or '').upper()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValidationError(
            'Upload a valid, uncorrupted JPG, PNG, or WEBP image file.'
        ) from exc
    finally:
        if hasattr(stream, 'closed') and not stream.closed and hasattr(stream, 'seek'):
            stream.seek(0)

    if detected_format not in ALLOWED_REPAIR_IMAGE_FORMATS:
        raise ValidationError(
            'Uploaded file content must be a genuine JPG, PNG, or WEBP image.'
        )
