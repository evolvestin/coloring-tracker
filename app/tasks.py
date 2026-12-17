import asyncio
import html
import logging
from io import StringIO
from urllib.parse import urlsplit

from celery import shared_task
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from app.models import ColoringSuggestion, StarDonation
from app.runtime_settings import get_runtime_setting

logger = logging.getLogger(__name__)
VARIANT_BACKFILL_LOCK = 'coloring-tracker:image-variant-backfill'
VARIANT_BACKFILL_MODELS = (
    ('app.ColoringBook', 'cover', 'cover_original', ('small', 'medium')),
    ('app.ColoringPagePhoto', 'image', 'original_image', ('small',)),
    ('app.ColoringColorCode', 'image', 'original_image', ('small',)),
)


@shared_task(rate_limit='1/s', acks_late=True, reject_on_worker_lost=True)
def generate_image_variants(model_label, object_id, source_name, sizes):
    """Generate disposable WebP variants from the edited display rendition."""
    from django.apps import apps

    model = apps.get_model(model_label)
    instance = model.objects.filter(pk=object_id).first()
    if instance is None:
        return False
    field = (
        instance.cover or instance.cover_original
        if model_label == 'app.ColoringBook'
        else instance.image or instance.original_image
    )
    if not field or field.name != source_name:
        return False
    _generate_variants(field, source_name, sizes)
    return True


def _generate_variants(field, source_name, sizes):
    from app.image_variants import VARIANT_STORAGE, build_variants, variant_name

    missing = [
        size for size in sizes
        if not VARIANT_STORAGE.exists(variant_name(source_name, size))
    ]
    if not missing:
        return
    try:
        outputs = build_variants(field, missing)
    except Exception:
        logger.exception('Could not build image variants for %s', field.name)
        return
    for size, output in outputs.items():
        try:
            name = variant_name(source_name, size)
            VARIANT_STORAGE.save(name, output)
        except Exception:
            logger.exception('Could not generate %s image variant for %s', size, field.name)


@shared_task
def schedule_missing_image_variants():
    """Start one resumable, low-priority sweep if no sweep is already running."""
    import redis
    from django.conf import settings

    client = redis.Redis.from_url(settings.CELERY_BROKER_URL)
    if client.set(VARIANT_BACKFILL_LOCK, '1', nx=True, ex=86400):
        rebuild_image_variants_step.delay(0, 0)
        return True
    return False


@shared_task(acks_late=True, reject_on_worker_lost=True)
def rebuild_image_variants_step(model_index=0, after_id=0, after_title=''):
    """Generate one missing image and enqueue the next step after a short pause."""
    import redis
    from django.apps import apps
    from django.conf import settings
    from app.image_variants import VARIANT_STORAGE, variant_name

    client = redis.Redis.from_url(settings.CELERY_BROKER_URL)
    if not client.exists(VARIANT_BACKFILL_LOCK):
        return False
    client.expire(VARIANT_BACKFILL_LOCK, 86400)

    try:
        backfill_interval = max(
            1.0, float(get_runtime_setting('IMAGE_VARIANT_BACKFILL_INTERVAL_SECONDS', 2))
        )
    except (TypeError, ValueError):
        logger.warning('Invalid image variant backfill interval; using the 2 second default')
        backfill_interval = 2.0

    for index in range(model_index, len(VARIANT_BACKFILL_MODELS)):
        label, primary_name, fallback_name, sizes = VARIANT_BACKFILL_MODELS[index]
        model = apps.get_model(label)
        queryset = model.objects.all()
        cursor_id = after_id if index == model_index else 0
        # Keep the cursor and ordering consistent across every step. Mixing title
        # order after the first PK-ordered item can skip books before that title.
        queryset = queryset.filter(pk__gt=cursor_id).order_by('pk')
        for instance in queryset.iterator(chunk_size=100):
            source = getattr(instance, primary_name) or getattr(instance, fallback_name)
            if not source:
                continue
            # Variants from the earlier implementation were keyed to the raw
            # source. Remove those disposable files when switching each record
            # to its edited display rendition.
            original = getattr(instance, fallback_name)
            if original and original.name != source.name:
                for size in sizes:
                    VARIANT_STORAGE.delete(variant_name(original.name, size))
            missing = [
                size for size in sizes
                if not VARIANT_STORAGE.exists(variant_name(source.name, size))
            ]
            if not missing:
                continue
            _generate_variants(source, source.name, missing)
            rebuild_image_variants_step.apply_async(
                args=(index, instance.pk, getattr(instance, 'title', '')),
                countdown=backfill_interval,
            )
            return True
        after_id = 0

    client.delete(VARIANT_BACKFILL_LOCK)
    logger.info('Image variant backfill completed')
    return True


@shared_task
def backup_tracker_database():
    """Run the Telegram database backup command in a Celery worker."""
    import time

    from app.backup_endpoint import record_backup_duration

    started_at = time.monotonic()
    output = StringIO()
    call_command('backupdb', stdout=output)
    duration_seconds = round(time.monotonic() - started_at, 3)
    try:
        record_backup_duration(duration_seconds)
    except Exception:
        logger.exception('Could not cache completed backup duration')
    return output.getvalue().strip()


def admin_suggestion_url(suggestion_id):
    webapp_url = get_runtime_setting('TELEGRAM_WEBAPP_URL').rstrip('/')
    parsed = urlsplit(webapp_url)
    base = f'{parsed.scheme}://{parsed.netloc}' if parsed.scheme and parsed.netloc else webapp_url
    if not base:
        raise RuntimeError('TELEGRAM_WEBAPP_URL обязателен.')
    return f'{base}{reverse("admin:app_coloringsuggestion_change", args=(suggestion_id,))}'


def _code_block(value, max_escaped_length):
    value = value or '—'
    escaped = html.escape(value, quote=False)
    if len(escaped) > max_escaped_length:
        low, high = 0, len(value)
        while low < high:
            middle = (low + high + 1) // 2
            if len(html.escape(value[:middle], quote=False)) <= max_escaped_length - 1:
                low = middle
            else:
                high = middle - 1
        escaped = html.escape(value[:low], quote=False) + '…'
    return f'<pre>{escaped}</pre>'


def suggestion_notification_text(suggestion):
    user = suggestion.user
    display_name = html.escape((user.display_name or 'Пользователь')[:300], quote=False)
    username = html.escape(
        (f'@{user.username}' if user.username else 'без username')[:300], quote=False
    )
    user_link = (
        f'<a href="tg://user?id={user.telegram_id}">Профиль пользователя</a>'
        if user.telegram_id
        else 'Профиль пользователя недоступен в Telegram'
    )
    return (
        f'<b>{display_name}</b> ({username}) предложил раскраску\n\n'
        f'{_code_block(suggestion.title, 900)}\n'
        f'{_code_block(suggestion.source_text, 1800)}\n\n'
        'Ответьте на это сообщение, чтобы отправить ответ пользователю.\n'
        f'<a href="{html.escape(admin_suggestion_url(suggestion.pk), quote=True)}">'
        f'Открыть предложение в админке</a>\n{user_link}'
    )


async def _send_telegram_message(text, chat_id):
    # Keep aiogram's large Pydantic model graph out of the Django web startup
    # path. Import it only in the worker when a Telegram notification is sent.
    from aiogram import Bot
    from aiogram.client.default import DefaultBotProperties
    from aiogram.enums import ParseMode

    token = get_runtime_setting('TELEGRAM_BOT_TOKEN')
    if not token or not chat_id:
        raise RuntimeError('TELEGRAM_BOT_TOKEN и TELEGRAM_SUGGESTIONS_CHAT_ID обязательны.')
    async with Bot(token, default=DefaultBotProperties(parse_mode=ParseMode.HTML)) as bot:
        return await bot.send_message(chat_id=chat_id, text=text, disable_web_page_preview=True)


@shared_task
def send_suggestion_notification(suggestion_id):
    suggestion = ColoringSuggestion.objects.select_related('user').get(pk=suggestion_id)
    try:
        sent_message = asyncio.run(
            _send_telegram_message(
                suggestion_notification_text(suggestion),
                get_runtime_setting('TELEGRAM_SUGGESTIONS_CHAT_ID'),
            )
        )
    except Exception as exc:
        logger.exception('Could not notify Telegram about suggestion %s', suggestion_id)
        suggestion.notification_error = str(exc)[:4000]
        suggestion.save(update_fields=('notification_error', 'updated_at'))
        return False
    suggestion.notification_sent_at = timezone.now()
    suggestion.notification_error = ''
    suggestion.moderation_chat_id = sent_message.chat.id
    suggestion.moderation_message_id = sent_message.message_id
    suggestion.save(
        update_fields=(
            'notification_sent_at',
            'notification_error',
            'moderation_chat_id',
            'moderation_message_id',
            'updated_at',
        )
    )
    return True


def donation_notification_text(donation):
    user = donation.user
    display_name = html.escape((user.display_name or 'Пользователь')[:300], quote=False)
    username = html.escape(
        (f'@{user.username}' if user.username else 'без username')[:300], quote=False
    )
    # ``tg://user`` is not consistently clickable in group/channel messages.
    # A public username gives moderators a portable, working profile link.
    user_link = (
        f'<a href="https://t.me/{html.escape(user.username, quote=True)}">Открыть профиль</a>'
        if user.username
        else 'Профиль пользователя недоступен: нет username'
    )
    return (
        '✨ <b>Новая поддержка проекта</b>\n\n'
        f'<b>{donation.amount} Stars</b> от {display_name} ({username})\n'
        f'{user_link}'
    )


@shared_task
def send_donation_notification(donation_id):
    donation = StarDonation.objects.select_related('user').get(pk=donation_id)
    if donation.status != StarDonation.STATUS_SUCCEEDED or donation.is_test:
        return False
    if donation.notification_sent_at:
        return True
    try:
        sent_message = asyncio.run(
            _send_telegram_message(
                donation_notification_text(donation),
                get_runtime_setting('TELEGRAM_SUGGESTIONS_CHAT_ID'),
            )
        )
    except Exception as exc:
        logger.exception('Could not notify about donation %s', donation_id)
        donation.notification_error = str(exc)[:4000]
        donation.save(update_fields=('notification_error', 'updated_at'))
        return False
    donation.notification_sent_at = timezone.now()
    donation.notification_error = ''
    donation.notification_chat_id = sent_message.chat.id
    donation.notification_message_id = sent_message.message_id
    donation.save(
        update_fields=(
            'notification_sent_at',
            'notification_error',
            'notification_chat_id',
            'notification_message_id',
            'updated_at',
        )
    )
    return True


@shared_task
def retry_pending_donation_notifications():
    """Requeue notifications missed while Redis or Telegram was unavailable."""
    donation_ids = StarDonation.objects.filter(
        status=StarDonation.STATUS_SUCCEEDED,
        is_test=False,
        notification_sent_at__isnull=True,
    ).values_list('pk', flat=True)[:100]
    for donation_id in donation_ids:
        send_donation_notification.delay(donation_id)
    return len(donation_ids)
