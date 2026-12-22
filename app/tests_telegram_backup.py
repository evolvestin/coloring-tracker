import json
import os
import tempfile
import zipfile
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import Mock, patch

from django.test import TestCase

from app.models import ColoringBook, ColoringPage, ColoringPagePhoto, TelegramBackup, TrackerUser, UserBook
from app.telegram_backup import (
    SPLIT_ARCHIVE_FORMAT,
    TelegramBackupError,
    TelegramBotApi,
    TelegramDocument,
    create_backup_archive,
    download_backup,
    download_manifest_backup,
    extract_backup_archive,
    load_manifest,
    read_backup_manifest_metadata,
    upload_backup,
)
from app.management.commands.restoredb import Command as RestoreCommand


class FakeTelegramClient:
    downloaded_files = {}
    media_group_sizes = []
    captions = {}
    deleted_message_ids = []

    def __init__(self, token=None):
        self.next_message_id = 100

    def send_document(self, path, *, filename, caption):
        message_id = self.next_message_id
        self.next_message_id += 1
        file_id = f'file-{message_id}'
        type(self).downloaded_files[file_id] = Path(path).read_bytes()
        type(self).captions[message_id] = caption
        return TelegramDocument(message_id, file_id, f'unique-{message_id}')

    def send_media_group(self, paths, *, filenames, file_ids=None, captions=None):
        type(self).media_group_sizes.append(len(paths))
        documents = []
        for index, (path, filename) in enumerate(zip(paths, filenames, strict=True)):
            caption = captions[index] if captions is not None else ''
            message_id = self.next_message_id
            self.next_message_id += 1
            if file_ids is None or not file_ids[index]:
                document = self.send_document(path, filename=filename, caption=caption)
            else:
                document = TelegramDocument(message_id, file_ids[index], f'unique-{message_id}')
                type(self).captions[message_id] = caption
            documents.append(document)
        return documents

    def edit_message_caption(self, message_id, caption):
        type(self).captions[message_id] = caption

    def delete_message(self, message_id):
        type(self).deleted_message_ids.append(message_id)

    def download_file(self, file_id, destination):
        Path(destination).write_bytes(type(self).downloaded_files[file_id])


class TelegramBackupTests(TestCase):
    def setUp(self):
        FakeTelegramClient.downloaded_files = {}
        FakeTelegramClient.media_group_sizes = []
        FakeTelegramClient.captions = {}
        FakeTelegramClient.deleted_message_ids = []

    def test_send_document_outside_shared_volume_streams_multipart(self):
        source = self._temp_file(b'backup-content')
        session = Mock()
        session.post.return_value.status_code = 200
        session.post.return_value.json.return_value = {
            'ok': True,
            'result': {'message_id': 42, 'document': {'file_id': 'file-42'}},
        }
        with tempfile.TemporaryDirectory() as shared, self.settings(
            TELEGRAM_BACKUP_LOCAL_FILE_MODE=True,
            TELEGRAM_BACKUP_SHARED_DIR=shared,
        ):
            api = TelegramBotApi(token='test-token', session=session)
            result = api.send_document(source, filename='database.dump', caption='')

        arguments = session.post.call_args.kwargs
        body = arguments['data']
        content = b''.join(body)
        self.assertEqual(len(body), len(content))
        message = BytesParser(policy=policy.default).parsebytes(
            b'Content-Type: ' + arguments['headers']['Content-Type'].encode()
            + b'\r\nMIME-Version: 1.0\r\n\r\n' + content
        )
        document = next(
            part for part in message.iter_parts()
            if part.get_param('name', header='content-disposition') == 'document'
        )
        self.assertEqual(document.get_filename(), 'database.dump')
        self.assertEqual(document.get_payload(decode=True), b'backup-content')
        self.assertEqual(result.file_id, 'file-42')

    def test_split_archives_restore_database_and_media(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / 'database.dump'
            database.write_bytes(b'database')
            archive = root / 'media.zip'
            with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_STORED) as output:
                output.writestr('works/originals/photo.jpg', b'photo')
            with self.settings(
                TELEGRAM_BACKUP_PART_SIZE_BYTES=100,
                TELEGRAM_BACKUP_SHARED_DIR=directory,
            ), patch('app.telegram_backup.TelegramBotApi', FakeTelegramClient):
                backup = upload_backup(str(database), media_archive=archive)
                restored = root / 'restored.dump'
                media_root = root / 'restored-media'
                manifest = download_manifest_backup(
                    backup.manifest_file_id, str(restored), media_root=media_root
                )
            self.assertEqual(manifest['format'], SPLIT_ARCHIVE_FORMAT)
            self.assertEqual(restored.read_bytes(), b'database')
            self.assertEqual((media_root / 'works/originals/photo.jpg').read_bytes(), b'photo')

    def test_upload_publishes_small_dump_as_part_and_manifest(self):
        source = self._temp_file(b'backup-content')
        with tempfile.TemporaryDirectory() as workdir, self.settings(
            TELEGRAM_BACKUP_PART_SIZE_BYTES=100,
            TELEGRAM_BACKUP_SHARED_DIR=workdir,
        ), patch('app.telegram_backup.TelegramBotApi', FakeTelegramClient):
            backup = upload_backup(source, source_filename='coloring-tracker.dump')

        self.assertEqual(backup.status, TelegramBackup.Status.UPLOADED)
        self.assertEqual(backup.part_count, 1)
        self.assertEqual(FakeTelegramClient.media_group_sizes, [2])
        self.assertEqual(
            FakeTelegramClient.captions[backup.manifest_message_id],
            f'<code>{backup.manifest_file_id}</code>',
        )
        manifest = self._load_fake_manifest(backup.manifest_file_id)
        self.assertEqual(manifest['parts'][0]['file_id'], 'file-100')

    def test_backup_command_description_contains_only_manifest_file_id(self):
        set_response = Mock(status_code=200)
        set_response.json.return_value = {'ok': True, 'result': True}
        get_response = Mock(status_code=200)
        get_response.json.return_value = {
            'ok': True,
            'result': [{'command': 'backup', 'description': 'manifest-file-id'}],
        }
        session = Mock()
        session.post.side_effect = [set_response, get_response]
        with self.settings(TELEGRAM_BOT_TOKEN='test-token'):
            api = TelegramBotApi(session=session)
            api.set_backup_command(396978030, 'manifest-file-id')
            file_id = api.get_backup_command_file_id(396978030)

        command_call_data = session.post.call_args_list[0].kwargs['data']
        self.assertEqual(
            json.loads(command_call_data['commands']),
            [{'command': 'backup', 'description': 'manifest-file-id'}],
        )
        self.assertEqual(
            json.loads(command_call_data['scope']),
            {'type': 'chat', 'chat_id': 396978030},
        )
        self.assertEqual(file_id, 'manifest-file-id')

    def test_restore_uses_backup_command_description_when_database_is_empty(self):
        with patch('app.management.commands.restoredb.TelegramBotApi') as api_class:
            api_class.return_value.get_backup_command_file_id.return_value = 'manifest-file-id'

            selected = RestoreCommand()._select_backup(None)

        self.assertEqual(selected, 'manifest-file-id')
        api_class.return_value.get_backup_command_file_id.assert_called_once_with(396978030)

    def test_restore_prefers_manifest_file_id_stored_in_database(self):
        backup = TelegramBackup.objects.create(
            source_filename='backup.zip',
            size_bytes=10,
            sha256='a' * 64,
            part_count=1,
            manifest_file_id='database-file-id',
            status=TelegramBackup.Status.UPLOADED,
        )
        with patch('app.management.commands.restoredb.TelegramBotApi') as api_class:
            selected = RestoreCommand()._select_backup(None)

        self.assertEqual(selected, backup)
        api_class.assert_not_called()

    def test_manifest_file_id_keeps_backup_summary_available_without_database_row(self):
        source = self._temp_file(b'backup-content')
        with tempfile.TemporaryDirectory() as workdir, self.settings(
            TELEGRAM_BACKUP_PART_SIZE_BYTES=100,
            TELEGRAM_BACKUP_SHARED_DIR=workdir,
        ), patch('app.telegram_backup.TelegramBotApi', FakeTelegramClient):
            backup = upload_backup(source, source_filename='coloring-tracker.backup.zip')
            file_id = backup.manifest_file_id
            backup.delete()

            metadata = read_backup_manifest_metadata(file_id)

        self.assertEqual(metadata['source_filename'], 'coloring-tracker.backup.zip')
        self.assertEqual(metadata['size_bytes'], 14)
        self.assertEqual(len(metadata['parts']), 1)

    def test_backup_archive_contains_database_and_media(self):
        with tempfile.TemporaryDirectory() as workdir:
            root = Path(workdir)
            db_dump = root / 'db.dump'
            media_root = root / 'media'
            archive_path = root / 'backup.zip'
            extracted_root = root / 'extracted'
            db_dump.write_bytes(b'postgres-dump')
            (media_root / 'books' / 'covers').mkdir(parents=True)
            (media_root / 'books' / 'covers' / 'processed.webp').write_bytes(b'derivative')
            (media_root / 'books' / 'cover-originals').mkdir(parents=True)
            (media_root / 'books' / 'cover-originals' / 'book.jpg').write_bytes(b'image-bytes')
            (media_root / 'works' / '2026' / '12').mkdir(parents=True)
            (media_root / 'works' / '2026' / '12' / 'small.webp').write_bytes(b'derivative')
            (media_root / 'works' / 'originals' / '2026' / '12').mkdir(parents=True)
            (media_root / 'works' / 'originals' / '2026' / '12' / 'photo.png').write_bytes(
                b'original-image'
            )
            book = ColoringBook.objects.create(
                title='Backup fixture',
                cover='books/covers/processed.webp',
                cover_original='books/cover-originals/book.jpg',
            )
            user = TrackerUser.objects.create(session_key='backup-test')
            user_book = UserBook.objects.create(book=book, user=user)
            page = ColoringPage.objects.create(book=book, number=1)
            ColoringPagePhoto.objects.create(
                user_book=user_book,
                page=page,
                image='works/2026/12/small.webp',
                original_image='works/originals/2026/12/photo.png',
            )

            create_backup_archive(db_dump, media_root, archive_path)

            with zipfile.ZipFile(archive_path) as archive:
                self.assertEqual(
                    sorted(archive.namelist()),
                    [
                        'db.dump',
                        'media/books/cover-originals/book.jpg',
                        'media/works/originals/2026/12/photo.png',
                    ],
                )
            extracted_db, extracted_media = extract_backup_archive(archive_path, extracted_root)

            self.assertEqual(extracted_db.read_bytes(), b'postgres-dump')
            self.assertEqual(
                (extracted_media / 'books' / 'cover-originals' / 'book.jpg').read_bytes(),
                b'image-bytes',
            )
            self.assertFalse(
                (extracted_media / 'books' / 'covers' / 'processed.webp').exists()
            )
            self.assertEqual(
                (extracted_media / 'works' / 'originals' / '2026' / '12' / 'photo.png').read_bytes(),
                b'original-image',
            )
            self.assertFalse((extracted_media / 'works' / '2026' / '12' / 'small.webp').exists())

    def test_media_groups_do_not_have_single_item_remainder(self):
        source = self._temp_file(b'abcdefghijk')
        with tempfile.TemporaryDirectory() as workdir, self.settings(
            TELEGRAM_BACKUP_PART_SIZE_BYTES=1,
            TELEGRAM_BACKUP_SHARED_DIR=workdir,
        ), patch('app.telegram_backup.TelegramBotApi', FakeTelegramClient):
            backup = upload_backup(source)

        self.assertEqual(backup.part_count, 11)
        self.assertEqual(FakeTelegramClient.media_group_sizes, [10, 2])

    def test_media_groups_handle_twenty_plus_parts(self):
        with tempfile.TemporaryDirectory() as workdir, self.settings(
            TELEGRAM_BACKUP_PART_SIZE_BYTES=1,
            TELEGRAM_BACKUP_SHARED_DIR=workdir,
        ), patch('app.telegram_backup.TelegramBotApi', FakeTelegramClient):
            for part_count in (20, 21):
                source = self._temp_file(b'x' * part_count)
                backup = upload_backup(source)
                self.assertEqual(backup.part_count, part_count)

        self.assertEqual(FakeTelegramClient.media_group_sizes, [10, 9, 2, 10, 10, 2])
        self.assertTrue(all(2 <= size <= 10 for size in FakeTelegramClient.media_group_sizes))

    def test_portable_restore_does_not_require_database_index(self):
        source = self._temp_file(b'backup-content')
        with tempfile.TemporaryDirectory() as workdir, self.settings(
            TELEGRAM_BACKUP_PART_SIZE_BYTES=100,
            TELEGRAM_BACKUP_SHARED_DIR=workdir,
        ), patch('app.telegram_backup.TelegramBotApi', FakeTelegramClient):
            backup = upload_backup(source)
            backup.delete()
            destination = self._temp_file(b'')
            download_manifest_backup(backup.manifest_file_id, destination)

        self.assertEqual(Path(destination).read_bytes(), b'backup-content')

    def test_index_restore_checks_part_and_assembled_hashes(self):
        source = self._temp_file(b'backup-content')
        with tempfile.TemporaryDirectory() as workdir, self.settings(
            TELEGRAM_BACKUP_SHARED_DIR=workdir,
        ), patch('app.telegram_backup.TelegramBotApi', FakeTelegramClient):
            backup = upload_backup(source)
            destination = self._temp_file(b'')
            download_backup(backup, destination)
            FakeTelegramClient.downloaded_files[backup.parts.get().file_id] = b'tampered'
            with self.assertRaises(TelegramBackupError):
                download_backup(backup, self._temp_file(b''))

    def test_manifest_rejects_size_mismatch_and_non_integer(self):
        manifest = {
            'format': 'assethub-telegram-backup-v2',
            'backup_id': '00000000-0000-0000-0000-000000000001',
            'source_filename': 'x.dump',
            'size_bytes': 2,
            'sha256': 'a' * 64,
            'parts': [
                {
                    'part_number': 1,
                    'filename': 'x',
                    'size_bytes': 1,
                    'sha256': 'b' * 64,
                    'file_id': 'file-1',
                }
            ],
        }
        path = self._temp_file(json.dumps(manifest).encode())
        with self.assertRaises(TelegramBackupError):
            load_manifest(path)
        manifest['size_bytes'] = '1'
        Path(path).write_text(json.dumps(manifest), encoding='utf-8')
        with self.assertRaises(TelegramBackupError):
            load_manifest(path)

    @staticmethod
    def _temp_file(content):
        fd, path = tempfile.mkstemp()
        os.close(fd)
        Path(path).write_bytes(content)
        return path

    @staticmethod
    def _load_fake_manifest(file_id):
        path = TelegramBackupTests._temp_file(FakeTelegramClient.downloaded_files[file_id])
        try:
            return load_manifest(path)
        finally:
            os.unlink(path)
