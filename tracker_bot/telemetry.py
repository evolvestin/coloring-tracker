"""Log Telegram bot actions without persisting message contents or update payloads."""

import logging
import time
from pathlib import Path

from aiogram.dispatcher.middlewares.base import BaseMiddleware
from asgiref.sync import sync_to_async

logger = logging.getLogger(__name__)
POLL_ERROR_MARKER = 'heartbeat_bot_poll_error'


class TelegramPollingErrorHandler(logging.Handler):
    """Expose recent long-poll failures to the health endpoint, without log text."""

    def emit(self, record):
        if 'Failed to fetch updates' not in record.getMessage():
            return
        try:
            from django.conf import settings

            marker = Path(settings.BASE_DIR) / 'data' / POLL_ERROR_MARKER
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
        except Exception:
            self.handleError(record)


def clear_polling_error_marker():
    from django.conf import settings

    marker = Path(settings.BASE_DIR) / 'data' / POLL_ERROR_MARKER
    marker.unlink(missing_ok=True)


def _event_user(update):
    for name in ('message', 'edited_message', 'callback_query', 'pre_checkout_query'):
        event = getattr(update, name, None)
        user = getattr(event, 'from_user', None) if event else None
        if user and not user.is_bot:
            return user
    return None


def _action_name(update):
    message = getattr(update, 'message', None)
    if message and message.successful_payment:
        return 'successful_payment'
    if getattr(update, 'pre_checkout_query', None):
        return 'pre_checkout'
    if getattr(update, 'callback_query', None):
        return 'callback_query'
    if message and message.text and message.text.startswith('/'):
        return message.text.split(maxsplit=1)[0].split('@', maxsplit=1)[0][:64]
    if message:
        return 'message'
    return 'update'


@sync_to_async
def _persist_action(telegram_user, action, status_code, duration_ms):
    from django.db import connections

    connections.close_all()
    try:
        _persist_action_record(telegram_user, action, status_code, duration_ms)
    finally:
        connections.close_all()


def _persist_action_record(telegram_user, action, status_code, duration_ms):
    from app.health_telemetry import record_user_activity
    from app.models import LogEntry, TrackerUser

    user = None
    if telegram_user:
        display_name = ' '.join(
            filter(None, (telegram_user.first_name, telegram_user.last_name))
        )
        user, _ = TrackerUser.objects.get_or_create(
            telegram_id=telegram_user.id,
            defaults={
                'username': telegram_user.username or '',
                'display_name': display_name,
            },
        )
        record_user_activity(user)
    LogEntry.objects.create(
        user=user,
        event_type=LogEntry.EVENT_TELEGRAM_ACTION,
        action=action,
        method='UPDATE',
        status_code=status_code,
        duration_ms=duration_ms,
    )
    clear_polling_error_marker()


class TelegramActionLoggingMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        telegram_user = _event_user(event)
        action = _action_name(event)
        started_at = time.perf_counter()
        status_code = 200
        try:
            return await handler(event, data)
        except Exception:
            status_code = 500
            raise
        finally:
            try:
                await _persist_action(
                    telegram_user,
                    action,
                    status_code,
                    max(0, round((time.perf_counter() - started_at) * 1000)),
                )
            except Exception:
                logger.exception('Could not persist Telegram bot activity.')
