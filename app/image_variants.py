"""Asynchronous, disposable image variants generated from immutable uploads."""

from functools import lru_cache
from hashlib import sha256
from io import BytesIO

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from PIL import Image, ImageOps


VARIANT_SIZES = {
    'small': (360, 480),
    'medium': (720, 960),
}
VARIANT_STORAGE = FileSystemStorage(
    location=settings.DERIVED_MEDIA_ROOT,
    base_url=settings.DERIVED_MEDIA_URL,
)


class _VariantNotFound(Exception):
    pass


@lru_cache(maxsize=65536)
def _existing_variant_name(name):
    # Positive entries are immutable: an upload gets a new storage path, and
    # deleting the owning object removes its public record as well. Do not cache
    # misses so background-generated variants become visible immediately.
    if not VARIANT_STORAGE.exists(name):
        raise _VariantNotFound(name)
    return name


def source_field_for(instance):
    """Return the edited, user-visible rendition used for small/medium variants."""
    if instance._meta.label == 'app.ColoringBook':
        return instance.cover or instance.cover_original
    return instance.image or instance.original_image


def variant_name(source_name, size):
    digest = sha256(source_name.encode()).hexdigest()[:24]
    return f'{digest}/{size}.webp'


def variant_url(field, size, updated_at=None):
    """Return a generated variant URL, or the original while generation is pending."""
    if not field:
        return ''
    if size == 'large':
        return _versioned(field.url, updated_at)
    if size not in VARIANT_SIZES:
        raise ValueError(f'Unsupported image size: {size}')
    name = variant_name(field.name, size)
    try:
        _existing_variant_name(name)
        return _versioned(VARIANT_STORAGE.url(name), updated_at)
    except _VariantNotFound:
        pass
    return _versioned(field.url, updated_at)


def _versioned(url, updated_at):
    return f'{url}?v={int(updated_at.timestamp())}' if updated_at else url


def build_variant(source, size):
    return build_variants(source, (size,))[size]


def build_variants(source, sizes):
    """Decode an edited rendition once and encode each requested WebP size."""
    try:
        source.open('rb')
        with Image.open(source) as opened:
            base = ImageOps.exif_transpose(opened)
            quality = 88 if 'color-codes/' in source.name else 80
            outputs = {}
            for size in sizes:
                image = base.copy()
                image.thumbnail(VARIANT_SIZES[size], Image.Resampling.LANCZOS)
                if image.mode not in ('RGB', 'RGBA'):
                    image = image.convert('RGBA' if 'A' in image.getbands() else 'RGB')
                canvas = Image.new('RGB', VARIANT_SIZES[size], '#fbf8f4')
                position = ((canvas.width - image.width) // 2, (canvas.height - image.height) // 2)
                if image.mode == 'RGBA':
                    canvas.paste(image, position, image)
                else:
                    canvas.paste(image.convert('RGB'), position)
                output = BytesIO()
                canvas.save(output, format='WEBP', quality=quality, method=5)
                outputs[size] = ContentFile(output.getvalue())
    finally:
        source.close()
    return outputs\n