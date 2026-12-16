import asyncio
import html
import logging
import os
from functools import wraps
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import BaseFilter, Command, CommandStart
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    WebAppInfo,
)
from asgiref.sync import sync_to_async

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'coloring_tracker.settings')
import django

django.setup()

from django.utils import timezone  # noqa: E402
from django.conf import settings  # noqa: E402
from django.db import connections  # noqa: E402

from app.models import ColoringSuggestion, TelegramBackup  # noqa: E402
from app.runtime_settings import get_runtime_setting  # noqa: E402
from app.telegram_backup import (  # noqa: E402
    TelegramBackupError,
    TelegramBotApi,
    read_backup_manifest_metadata,
)
from coloring_tracker.backup_constants import TELEGRAM_BACKUP_ADMIN_IDS  # noqa: E402
from app.views import record_successful_donation, validate_donation_pre_checkout  # noqa: E402
from tracker_bot.telemetry import (  # noqa: E402
    TelegramActionLoggingMiddleware,
    TelegramPollingErrorHandler,
)


def configured_moderation_chat_id():
    return get_runtime_setting('TELEGRAM_SUGGESTIONS_CHAT_ID', None)


def database_sync_to_async(function):
    """Run sync Django work off-loop and close thread-local DB connections."""
    @wraps(function)
    async def run(*args, **kwargs):
        def call():
            connections.close_all()
            try:
                return function(*args, **kwargs)
            finally:
                connections.close_all()

        return await sync_to_async(call)()

    return run


class ModerationReplyFilter(BaseFilter):
    async def __call__(self, message: Message) -> bool:
        chat_id = await database_sync_to_async(configured_moderation_chat_id)()
        return bool(message.reply_to_message and message.chat.id == chat_id)


@database_sync_to_async
def suggestion_for_reply(chat_id, message_id):
    return (
        ColoringSuggestion.objects.select_related('user')
        .filter(moderation_chat_id=chat_id, moderation_message_id=message_id)
        .first()
    )


@database_sync_to_async
def mark_reply_sent(suggestion_id):
    ColoringSuggestion.objects.filter(pk=suggestion_id).update(
        reply_sent_at=timezone.now(), reply_error='', updated_at=timezone.now()
    )


@database_sync_to_async
def mark_reply_error(suggestion_id, error):
    ColoringSuggestion.objects.filter(pk=suggestion_id).update(
        reply_error=str(error)[:4000], updated_at=timezone.now()
    )


async def copy_moderator_reply(message: Message):
    moderation_chat_id = await database_sync_to_async(configured_moderation_chat_id)()
    reply_to = message.reply_to_message
    if not moderation_chat_id or not reply_to or message.chat.id != moderation_chat_id:
        return

    suggestion = await suggestion_for_reply(moderation_chat_id, reply_to.message_id)
    if not suggestion:
        return
    if not suggestion.user.telegram_id:
        await mark_reply_error(suggestion.pk, 'У пользователя нет Telegram ID.')
        return

    try:
        await message.copy_to(chat_id=suggestion.user.telegram_id)
    except Exception as exc:
        logging.getLogger(__name__).exception(
            'Could not copy moderator reply for suggestion %s', suggestion.pk
        )
        await mark_reply_error(suggestion.pk, exc)
        return
    await mark_reply_sent(suggestion.pk)


@database_sync_to_async
def check_pre_checkout(payload, telegram_id, currency, total_amount):
    return validate_donation_pre_checkout(payload, telegram_id, currency, total_amount)


async def pre_checkout(query):
    telegram_id = query.from_user.id if query.from_user else None
    ok, error = await check_pre_checkout(
        query.invoice_payload, telegram_id, query.currency, query.total_amount
    )
    await query.answer(ok=ok, error_message=error or None)


@database_sync_to_async
def save_successful_payment(payload, telegram_id, payment):
    return record_successful_donation(payload, telegram_id, payment)


async def successful_payment(message: Message):
    payment = message.successful_payment
    if not payment or not message.from_user:
        return
    saved = await save_successful_payment(payment.invoice_payload, message.from_user.id, payment)
    if saved:
        await message.answer('Спасибо за поддержку трекера! ✨')


async def start(message: Message):
    app_url = (await database_sync_to_async(get_runtime_setting)('TELEGRAM_WEBAPP_URL')).rstrip('/')
    if not app_url:
        await message.answer('Укажите TELEGRAM_WEBAPP_URL в Runtime settings, чтобы открыть трекер.')
        return
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text='Открыть трекер раскрасок', web_app=WebAppInfo(url=app_url))]
        ]
    )
    await message.answer('Добро пожаловать в трекер раскрасок!', reply_markup=keyboard)


@database_sync_to_async
def latest_backup():
    return TelegramBackup.objects.filter(status=TelegramBackup.Status.UPLOADED).first()


@database_sync_to_async
def read_backup_command_file_id(admin_id):
    return TelegramBotApi().get_backup_command_file_id(admin_id)


@database_sync_to_async
def read_backup_metadata(file_id):
    return read_backup_manifest_metadata(file_id)


async def show_backup(message: Message):
    if not message.from_user or message.from_user.id not in TELEGRAM_BACKUP_ADMIN_IDS:
        return

    backup = await latest_backup()
    file_id = backup.manifest_file_id if backup else ''
    if not file_id:
        try:
            file_id = await read_backup_command_file_id(message.from_user.id)
        except TelegramBackupError:
            await message.answer('Информация о резервной копии пока недоступна.')
            return

    if backup:
        source_filename = html.escape(backup.source_filename)
        await message.answer(
            'Последняя резервная копия\n'
            f'Файл: <code>{source_filename}</code>\n'
            f'Создана: {timezone.localtime(backup.created_at):%d.%m.%Y %H:%M}\n'
            f'Размер: {backup.size_bytes:,} байт\n'
            f'Частей: {backup.part_count}\n'
            f'SHA-256: <code>{backup.sha256}</code>\n'
            f'file_id: <code>{html.escape(file_id)}</code>',
            parse_mode='HTML',
        )
    else:
        try:
            manifest = await read_backup_metadata(file_id)
        except TelegramBackupError:
            await message.answer('Метаданные копии недоступны, file_id сохранён в команде.')
            return
        await message.answer(
            'Последняя резервная копия\n'
            f'Файл: <code>{html.escape(manifest["source_filename"])}</code>\n'
            f'Размер: {manifest["size_bytes"]:,} байт\n'
            f'Файлов и частей: {manifest.get("part_count", len(manifest.get("parts", [])))}\n'
            f'SHA-256: <code>{manifest["sha256"]}</code>\n'
            f'file_id: <code>{html.escape(file_id)}</code>',
            parse_mode='HTML',
        )


async def main():
    token = await database_sync_to_async(get_runtime_setting)('TELEGRAM_BOT_TOKEN')
    if not token:
        raise RuntimeError('TELEGRAM_BOT_TOKEN is required for the bot service.')
    logging.getLogger('aiogram.dispatcher').addHandler(TelegramPollingErrorHandler())
    dispatcher = Dispatcher()
    dispatcher.update.outer_middleware(TelegramActionLoggingMiddleware())
    dispatcher.message.register(copy_moderator_reply, ModerationReplyFilter())
    dispatcher.pre_checkout_query.register(pre_checkout)
    dispatcher.message.register(successful_payment, F.successful_payment)
    dispatcher.message.register(start, CommandStart())
    async with Bot(token) as bot:
        backup = await latest_backup()
        if backup and backup.manifest_file_id:
            for admin_id in TELEGRAM_BACKUP_ADMIN_IDS:
                try:
                    await bot.set_my_commands(
                        [BotCommand(command='backup', description=backup.manifest_file_id)],
                        scope=BotCommandScopeChat(chat_id=admin_id),
                    )
                except Exception:
                    logging.getLogger(__name__).exception(
                        'Could not sync /backup command for Telegram admin %s', admin_id
                    )
        dispatcher.message.register(show_backup, Command('backup'))
        async def update_heartbeat():
            heartbeat = Path(settings.BASE_DIR) / 'data' / 'heartbeat_bot'
            heartbeat.parent.mkdir(parents=True, exist_ok=True)
            while True:
                heartbeat.touch()
                await asyncio.sleep(20)

        heartbeat_task = asyncio.create_task(update_heartbeat())
        try:
            await dispatcher.start_polling(bot)
        finally:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
