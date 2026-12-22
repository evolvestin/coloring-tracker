import os
import shutil
import subprocess
import tempfile
from urllib.parse import urlparse

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from app.models import RuntimeSetting, TelegramBackup
from app.telegram_backup import (
    LEGACY_MANIFEST_FORMAT,
    TelegramBackupError,
    TelegramBotApi,
    download_backup,
    download_manifest_backup,
    extract_backup_archive,
)
from app.runtime_settings import get_runtime_setting
from coloring_tracker.backup_constants import TELEGRAM_BACKUP_ADMIN_IDS


class Command(BaseCommand):
    help = 'Restore PostgreSQL from Telegram. Destructive.'

    def add_arguments(self, parser):
        parser.add_argument('--confirm', action='store_true')
        parser.add_argument(
            '--if-empty',
            action='store_true',
            help='Restore from the bot /backup command only when users and settings are absent',
        )
        parser.add_argument(
            '--manifest-file-id',
            help='Telegram file_id of the JSON manifest; DB metadata is not required',
        )
        parser.add_argument(
            'reference',
            nargs='?',
            help='Telegram message id or private-channel URL; omitted means latest DB backup',
        )

    def handle(self, *args, **options):
        automatic = options['if_empty']
        if automatic and (options['manifest_file_id'] or options['reference']):
            raise CommandError('--if-empty cannot be combined with an explicit backup reference')
        if automatic and not self._database_is_empty():
            self.stdout.write('Automatic restore skipped: database already has users or settings.')
            return
        if not automatic and not options['confirm']:
            raise CommandError('Refusing restore: pass --confirm')
        if not automatic and not get_runtime_setting('TELEGRAM_BACKUP_ENABLED', False):
            raise CommandError('Telegram backup is disabled')

        bootstrap_token = os.getenv('TELEGRAM_BACKUP_TOKEN', '').strip() if automatic else None
        if automatic and not bootstrap_token:
            raise CommandError('TELEGRAM_BACKUP_TOKEN is required to restore an empty database')
        manifest_file_id = options['manifest_file_id']
        reference = options['reference']
        if manifest_file_id and reference:
            raise CommandError('Use either --manifest-file-id or a message reference, not both')
        if reference and not self._is_message_reference(reference):
            manifest_file_id = reference.strip()
        if automatic:
            try:
                manifest_file_id = TelegramBotApi(token=bootstrap_token).get_backup_command_file_id(
                    TELEGRAM_BACKUP_ADMIN_IDS[0]
                )
            except TelegramBackupError as error:
                raise CommandError(f'Could not read the Telegram /backup command: {error}') from error

        fd, path = tempfile.mkstemp(suffix='.dump')
        os.close(fd)
        extract_dir = tempfile.mkdtemp(prefix='restore-archive-')
        try:
            restore_media = settings.ENVIRONMENT == 'PROD'
            media_root = settings.MEDIA_ROOT if restore_media else None
            extracted_media_dir = None
            try:
                if manifest_file_id:
                    manifest = download_manifest_backup(
                        manifest_file_id,
                        path,
                        media_root=media_root,
                        token=bootstrap_token,
                    )
                    if manifest['format'] == LEGACY_MANIFEST_FORMAT:
                        db_restore_path, extracted_media_dir = extract_backup_archive(
                            path, extract_dir, include_media=restore_media
                        )
                    else:
                        db_restore_path = path
                else:
                    backup = self._select_backup(reference)
                    if isinstance(backup, str) or backup.manifest_file_id:
                        file_id = backup if isinstance(backup, str) else backup.manifest_file_id
                        manifest = download_manifest_backup(
                            file_id, path, media_root=media_root
                        )
                        if manifest['format'] == LEGACY_MANIFEST_FORMAT:
                            db_restore_path, extracted_media_dir = extract_backup_archive(
                                path, extract_dir, include_media=restore_media
                            )
                        else:
                            db_restore_path = path
                    else:
                        download_backup(backup, path)
                        db_restore_path, extracted_media_dir = extract_backup_archive(
                            path, extract_dir, include_media=restore_media
                        )
            except TelegramBackupError as error:
                raise CommandError(f'Telegram restore download failed: {error}') from error

            if extracted_media_dir is not None:
                self._restore_media(extracted_media_dir)

            database = settings.DATABASES['default']
            restore_environment = {
                **os.environ,
                'PGPASSWORD': database.get('PASSWORD', ''),
                'PGHOST': database.get('HOST', ''),
                'PGPORT': str(database.get('PORT', '5432')),
                'PGUSER': database.get('USER', ''),
            }
            try:
                result = subprocess.run(
                    [
                        'pg_restore',
                        '--clean',
                        '--if-exists',
                        '--single-transaction',
                        '--no-owner',
                        '--dbname',
                        database['NAME'],
                        db_restore_path,
                    ],
                    env=restore_environment,
                    capture_output=True,
                    text=True,
                )
            except FileNotFoundError as error:
                raise CommandError(
                    'PostgreSQL client tools are not installed in this environment'
                ) from error
            if result.returncode:
                raise CommandError('pg_restore failed: ' + result.stderr[-500:])
            call_command('migrate', interactive=False, verbosity=0)
            self.stdout.write(self.style.SUCCESS('Restore complete'))
        finally:
            if os.path.exists(path):
                os.unlink(path)
            shutil.rmtree(extract_dir, ignore_errors=True)

    @staticmethod
    def _database_is_empty():
        return not get_user_model().objects.exists() and not RuntimeSetting.objects.exists()

    @staticmethod
    def _restore_media(source_dir):
        media_root = settings.MEDIA_ROOT
        media_root.mkdir(parents=True, exist_ok=True)
        for source in source_dir.rglob('*'):
            if source.is_file():
                destination = media_root / source.relative_to(source_dir)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)

    def _select_backup(self, reference):
        if not reference:
            backup = TelegramBackup.objects.filter(status=TelegramBackup.Status.UPLOADED).first()
            if backup and backup.manifest_file_id:
                return backup
            admin_id = TELEGRAM_BACKUP_ADMIN_IDS[0]
            try:
                file_id = TelegramBotApi().get_backup_command_file_id(admin_id)
            except TelegramBackupError as error:
                if backup:
                    raise CommandError(
                        'The latest backup has no manifest file_id in the database, and '
                        f'Telegram command fallback failed: {error}'
                    ) from error
                raise CommandError(
                    'No uploaded Telegram backup was found in the database, and '
                    f'Telegram command fallback failed: {error}'
                ) from error
            return file_id

        message_id = self._parse_message_reference(reference)
        backup = (
            TelegramBackup.objects.filter(status=TelegramBackup.Status.UPLOADED)
            .filter(Q(parts__message_id=message_id) | Q(manifest_message_id=message_id))
            .distinct()
            .first()
        )
        if backup is None:
            raise CommandError(
                f'Telegram message {message_id} is not indexed in this database; '
                'use the manifest file_id when backup metadata is absent'
            )
        return backup

    @staticmethod
    def _is_message_reference(reference):
        value = reference.strip()
        if value.isdigit():
            return True
        parsed = urlparse(value)
        return parsed.scheme in ('http', 'https') and parsed.netloc in (
            't.me',
            'www.t.me',
            'telegram.me',
            'www.telegram.me',
        )

    @staticmethod
    def _parse_message_reference(reference):
        value = reference.strip()
        if value.isdigit():
            return int(value)
        parsed = urlparse(value)
        if parsed.scheme not in ('http', 'https') or parsed.netloc not in (
            't.me',
            'www.t.me',
            'telegram.me',
            'www.telegram.me',
        ):
            raise CommandError('Reference must be a Telegram message id or t.me URL')
        parts = [part for part in parsed.path.split('/') if part]
        if (
            len(parts) != 3
            or parts[0] != 'c'
            or not parts[1].isdigit()
            or not parts[2].isdigit()
        ):
            raise CommandError(
                'Only private-channel URLs like https://t.me/c/3980932874/10 are supported'
            )
        expected_channel = str(settings.TELEGRAM_BACKUP_CHAT_ID)
        if expected_channel != f'-100{parts[1]}':
            raise CommandError('Telegram URL points to a different channel')
        return int(parts[2])
