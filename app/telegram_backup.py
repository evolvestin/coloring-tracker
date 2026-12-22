import hashlib
import json
import math
import os
import re
import shutil
import stat
import tempfile
import zipfile
from contextlib import nullcontext
from dataclasses import dataclass
from html import escape
from pathlib import Path, PurePosixPath
from typing import BinaryIO
from uuid import UUID, uuid4

import requests
from django.conf import settings

from coloring_tracker.backup_constants import TELEGRAM_BACKUP_ADMIN_IDS

from .models import TelegramBackup, TelegramBackupPart


class TelegramBackupError(RuntimeError):
    """Raised when Telegram cannot accept or return a backup artifact."""


class _DocumentMultipart:
    """Stream a document to the Bot API without buffering or staging the file."""

    def __init__(self, path, filename, fields):
        self.path = path
        self.boundary = f'backup-{uuid4().hex}'
        boundary = self.boundary.encode('ascii')
        chunks = []
        for name, value in fields.items():
            chunks.append(
                b'--' + boundary + b'\r\n'
                + f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
                + str(value).encode('utf-8') + b'\r\n'
            )
        safe_filename = Path(filename).name.replace('"', '_').replace('\r', '_').replace('\n', '_')
        chunks.append(
            b'--' + boundary + b'\r\n'
            + f'Content-Disposition: form-data; name="document"; filename="{safe_filename}"\r\n'.encode()
            + b'Content-Type: application/octet-stream\r\n\r\n'
        )
        self.prefix = b''.join(chunks)
        self.suffix = b'\r\n--' + boundary + b'--\r\n'

    def __len__(self):
        return len(self.prefix) + os.path.getsize(self.path) + len(self.suffix)

    def __iter__(self):
        yield self.prefix
        with open(self.path, 'rb') as source:
            yield from iter(lambda: source.read(1024 * 1024), b'')
        yield self.suffix


LEGACY_MANIFEST_FORMAT = 'assethub-telegram-backup-v2'
MANIFEST_FORMAT = 'assethub-telegram-backup-v3'
SPLIT_ARCHIVE_FORMAT = 'assethub-telegram-backup-v4'


def _file_id_caption(file_id: str) -> str:
    return f'<code>{escape(file_id)}</code>'


@dataclass(frozen=True)
class TelegramDocument:
    message_id: int
    file_id: str
    file_unique_id: str


def sha256_file(path: str | os.PathLike[str]) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def create_backup_archive(
    db_dump_path: str | os.PathLike[str],
    media_root: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    *,
    compression: int = zipfile.ZIP_DEFLATED,
) -> None:
    media_root = Path(media_root)
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(
        destination,
        mode='w',
        compression=compression,
        allowZip64=True,
    ) as archive:
        archive.write(db_dump_path, arcname='db.dump')
        if not media_root.exists():
            return
        original_names = _referenced_original_media_names()
        for file_path in media_root.rglob('*'):
            if (
                file_path.is_file()
                and not file_path.is_symlink()
                and _is_original_media(file_path.relative_to(media_root))
                and file_path.relative_to(media_root).as_posix() in original_names
            ):
                archive.write(file_path, arcname=Path('media') / file_path.relative_to(media_root))


def create_media_archive(media_root, destination):
    """Archive referenced original media separately from the PostgreSQL dump."""
    root = Path(media_root)
    names = _referenced_original_media_names()
    with zipfile.ZipFile(destination, 'w', compression=zipfile.ZIP_STORED) as archive:
        if not root.exists():
            return
        for path in sorted(root.rglob('*')):
            relative = path.relative_to(root)
            if (
                path.is_file()
                and not path.is_symlink()
                and _is_original_media(relative)
                and relative.as_posix() in names
            ):
                archive.write(path, relative.as_posix())


def _is_original_media(relative_path: Path) -> bool:
    """Allow only canonical uploaded sources into the off-site backup."""
    path = relative_path.as_posix()
    return path.startswith(
        (
            'books/covers/',
            'books/cover-originals/',
            'works/originals/',
            'color-codes/originals/',
        )
    ) and '/cover-previews/' not in path


def _referenced_original_media_names() -> set[str]:
    """Return only source files referenced by image fields in the database."""
    from app.models import ColoringBook, ColoringColorCode, ColoringPagePhoto

    names = set()
    for model, primary_field, fallback_field in (
        (ColoringBook, 'cover_original', 'cover'),
        (ColoringPagePhoto, 'original_image', 'image'),
        (ColoringColorCode, 'original_image', 'image'),
    ):
        queryset = model.objects.only(primary_field, fallback_field)
        for instance in queryset.iterator(chunk_size=500):
            source = getattr(instance, primary_field) or getattr(instance, fallback_field)
            if source and _is_original_media(Path(source.name)):
                names.add(source.name)
    return names


def extract_backup_archive(
    archive_path: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    *,
    include_media: bool = True,
) -> tuple[Path, Path | None]:
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    db_dump_path = None
    media_path = None
    seen_names = set()
    with zipfile.ZipFile(archive_path, mode='r') as archive:
        for entry in archive.infolist():
            relative = PurePosixPath(entry.filename)
            if (
                relative.is_absolute()
                or not relative.parts
                or '..' in relative.parts
                or entry.filename in seen_names
            ):
                raise TelegramBackupError('Backup archive contains an unsafe or duplicate path')
            seen_names.add(entry.filename)
            mode = (entry.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise TelegramBackupError('Backup archive contains a symbolic link')
            if entry.is_dir():
                continue
            if relative == PurePosixPath('db.dump'):
                target = destination / 'db.dump'
                db_dump_path = target
            elif relative.parts[0] == 'media' and len(relative.parts) > 1:
                if not include_media:
                    continue
                target = destination.joinpath(*relative.parts)
                media_path = destination / 'media'
            else:
                raise TelegramBackupError('Backup archive contains an unexpected path')
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry, mode='r') as source, target.open('wb') as output:
                shutil.copyfileobj(source, output, length=1024 * 1024)
    if db_dump_path is None:
        raise TelegramBackupError('Backup archive does not contain db.dump')
    return db_dump_path, media_path


class TelegramBotApi:
    def __init__(self, *, token: str | None = None, base_url: str | None = None, session=None):
        self.token = token or os.getenv('TELEGRAM_BACKUP_TOKEN', '').strip()
        self.base_url = (base_url or settings.TELEGRAM_BACKUP_API_BASE_URL).rstrip('/')
        self.session = session or requests.Session()
        if not self.token:
            raise TelegramBackupError('Telegram backup bot token is not configured')

    def _url(self, method: str) -> str:
        return f'{self.base_url}/bot{self.token}/{method}'

    def _safe_error(self, value: object) -> str:
        return str(value).replace(self.token, '[redacted]')

    def _call(self, method: str, *, data=None, files=None, headers=None):
        try:
            response = self.session.post(
                self._url(method),
                data=data,
                files=files,
                headers=headers,
                timeout=(15, 3600),
            )
        except requests.RequestException as error:
            raise TelegramBackupError(
                f'Telegram {method} request failed: {self._safe_error(error.__class__.__name__)}'
            ) from error
        try:
            payload = response.json()
        except ValueError as error:
            raise TelegramBackupError(
                f'Telegram {method} returned invalid JSON (HTTP {response.status_code})'
            ) from error
        if not isinstance(payload, dict) or not payload.get('ok') or 'result' not in payload:
            description = (
                payload.get('description', 'unknown Telegram error')
                if isinstance(payload, dict)
                else 'invalid response'
            )
            raise TelegramBackupError(
                f'Telegram {method} failed (HTTP {response.status_code}): '
                f'{self._safe_error(description)}'
            )
        return payload['result']

    def probe(self) -> dict:
        chat_id = settings.TELEGRAM_BACKUP_CHAT_ID
        if not chat_id:
            raise TelegramBackupError('Telegram backup channel ID is not configured')
        result = self._call('getChat', data={'chat_id': str(chat_id)})
        if not isinstance(result, dict):
            raise TelegramBackupError('Telegram getChat returned an invalid response')
        return result

    @staticmethod
    def _backup_command_scope(admin_id: int) -> str:
        return json.dumps({'type': 'chat', 'chat_id': admin_id}, separators=(',', ':'))

    def set_backup_command(self, admin_id: int, file_id: str) -> None:
        """Expose /backup to one admin; its description is the manifest file_id only."""
        self._call(
            'setMyCommands',
            data={
                'commands': json.dumps(
                    [{'command': 'backup', 'description': file_id}], separators=(',', ':')
                ),
                'scope': self._backup_command_scope(admin_id),
            },
        )

    def get_backup_command_file_id(self, admin_id: int) -> str:
        """Read the manifest file_id from the admin-scoped /backup description."""
        commands = self._call(
            'getMyCommands', data={'scope': self._backup_command_scope(admin_id)}
        )
        if not isinstance(commands, list):
            raise TelegramBackupError('Telegram getMyCommands returned an invalid response')
        for command in commands:
            if isinstance(command, dict) and command.get('command') == 'backup':
                description = command.get('description')
                if isinstance(description, str) and description.strip():
                    return description.strip()
        raise TelegramBackupError('No manifest file_id is stored in the /backup command')

    def send_document(self, path: str, *, filename: str, caption: str) -> TelegramDocument:
        data = {
            'chat_id': str(settings.TELEGRAM_BACKUP_CHAT_ID),
            'caption': caption,
        }
        if caption:
            data['parse_mode'] = 'HTML'
        shared_root = Path(settings.TELEGRAM_BACKUP_SHARED_DIR).resolve()
        shared_file = Path(path).resolve().is_relative_to(shared_root)
        if settings.TELEGRAM_BACKUP_LOCAL_FILE_MODE and shared_file:
            data['document'] = Path(path).as_uri()
            result = self._call('sendDocument', data=data)
        elif settings.TELEGRAM_BACKUP_LOCAL_FILE_MODE:
            # The local Bot API runs in a separate container and cannot read
            # worker-local paths. Multipart streams the original file directly.
            body = _DocumentMultipart(path, filename, data)
            result = self._call(
                'sendDocument',
                data=body,
                headers={'Content-Type': f'multipart/form-data; boundary={body.boundary}'},
            )
        else:
            if os.path.getsize(path) > 50 * 1024 * 1024:
                raise TelegramBackupError(
                    'Large Telegram files require TELEGRAM_BACKUP_LOCAL_FILE_MODE=1 '
                    'and the local Bot API server'
                )
            with open(path, 'rb') as source:
                result = self._call(
                    'sendDocument',
                    data=data,
                    files={'document': (filename, source, 'application/octet-stream')},
                )
        document = result.get('document') if isinstance(result, dict) else None
        if not isinstance(document, dict) or not document.get('file_id'):
            raise TelegramBackupError('Telegram sendDocument returned no document')
        return TelegramDocument(
            message_id=int(result['message_id']),
            file_id=document['file_id'],
            file_unique_id=document.get('file_unique_id', ''),
        )

    def send_media_group(
        self,
        paths: list[str],
        *,
        filenames: list[str],
        file_ids: list[str | None] | None = None,
        captions: list[str] | None = None,
    ) -> list[TelegramDocument]:
        if (
            not 2 <= len(paths) <= 10
            or len(paths) != len(filenames)
            or (file_ids is not None and len(file_ids) != len(paths))
            or (captions is not None and len(captions) != len(paths))
        ):
            raise TelegramBackupError('Telegram media group must contain 2-10 documents')

        media = []
        opened = []
        files = {}
        try:
            for index, (path, filename) in enumerate(zip(paths, filenames, strict=True)):
                existing_file_id = file_ids[index] if file_ids is not None else None
                caption = captions[index] if captions is not None else ''
                if existing_file_id:
                    media_path = existing_file_id
                elif not settings.TELEGRAM_BACKUP_LOCAL_FILE_MODE:
                    if os.path.getsize(path) > 50 * 1024 * 1024:
                        raise TelegramBackupError(
                            'Large Telegram files require TELEGRAM_BACKUP_LOCAL_FILE_MODE=1 '
                            'and the local Bot API server'
                        )
                    field_name = f'document{index}'
                    source = open(path, 'rb')
                    opened.append(source)
                    files[field_name] = (filename, source, 'application/octet-stream')
                    media_path = f'attach://{field_name}'
                else:
                    media_path = Path(path).as_uri()
                media_item = {
                    'type': 'document',
                    'media': media_path,
                    'disable_content_type_detection': True,
                }
                if caption:
                    media_item['caption'] = caption
                    media_item['parse_mode'] = 'HTML'
                media.append(media_item)
            result = self._call(
                'sendMediaGroup',
                data={
                    'chat_id': str(settings.TELEGRAM_BACKUP_CHAT_ID),
                    'media': json.dumps(media, separators=(',', ':')),
                },
                files=files or None,
            )
        finally:
            for source in opened:
                source.close()

        if not isinstance(result, list) or len(result) != len(paths):
            raise TelegramBackupError('Telegram sendMediaGroup returned an invalid response')
        documents = []
        for message in result:
            document = message.get('document') if isinstance(message, dict) else None
            if not isinstance(document, dict) or not document.get('file_id'):
                raise TelegramBackupError('Telegram sendMediaGroup returned a non-document')
            documents.append(
                TelegramDocument(
                    message_id=int(message['message_id']),
                    file_id=document['file_id'],
                    file_unique_id=document.get('file_unique_id', ''),
                )
            )
        return documents

    def edit_message_caption(self, message_id: int, caption: str) -> None:
        self._call(
            'editMessageCaption',
            data={
                'chat_id': str(settings.TELEGRAM_BACKUP_CHAT_ID),
                'message_id': str(message_id),
                'caption': caption,
                'parse_mode': 'HTML',
            },
        )

    def delete_message(self, message_id: int) -> None:
        self._call(
            'deleteMessage',
            data={
                'chat_id': str(settings.TELEGRAM_BACKUP_CHAT_ID),
                'message_id': str(message_id),
            },
        )

    def get_file_path(self, file_id: str) -> str:
        result = self._call('getFile', data={'file_id': file_id})
        file_path = result.get('file_path') if isinstance(result, dict) else None
        if not file_path:
            raise TelegramBackupError('Telegram getFile returned no file path')
        return file_path

    def download_file(self, file_id: str, destination: str | os.PathLike[str]) -> None:
        file_path = self.get_file_path(file_id)
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)

        if settings.TELEGRAM_BACKUP_LOCAL_FILE_MODE and os.path.isabs(file_path):
            try:
                shutil.copyfile(file_path, destination)
                return
            except OSError as error:
                raise TelegramBackupError(f'Cannot copy local Telegram file: {error}') from error

        url = f'{self.base_url}/file/bot{self.token}/{file_path}'
        try:
            with self.session.get(url, stream=True, timeout=(15, 3600)) as response:
                response.raise_for_status()
                with open(destination, 'wb') as output:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            output.write(chunk)
        except requests.RequestException as error:
            raise TelegramBackupError(
                f'Telegram file download failed: {self._safe_error(error)}'
            ) from error


def _copy_part(source: BinaryIO, destination: str, limit: int) -> int:
    written = 0
    with open(destination, 'wb') as output:
        while written < limit:
            chunk = source.read(min(1024 * 1024, limit - written))
            if not chunk:
                break
            output.write(chunk)
            written += len(chunk)
    os.chmod(destination, 0o644)
    return written


def _part_paths(path: str, workdir: str, part_size: int) -> list[tuple[int, str, int]]:
    total_size = os.path.getsize(path)
    if total_size == 0:
        raise TelegramBackupError('Cannot upload an empty backup file')
    if part_size <= 0:
        raise TelegramBackupError('Telegram backup part size must be positive')
    count = math.ceil(total_size / part_size)
    if count == 1:
        return [(1, path, total_size)]

    parts = []
    with open(path, 'rb') as source:
        for number in range(1, count + 1):
            part_path = os.path.join(workdir, f'part-{number:04d}')
            size = _copy_part(source, part_path, part_size)
            parts.append((number, part_path, size))
    return parts


def _prepare_source_parts(
    path: str, workdir: str, part_size: int
) -> tuple[list[tuple[int, str, int, str]], str]:
    total_size = os.path.getsize(path)
    if part_size <= 0:
        raise TelegramBackupError('Telegram backup part size must be positive')
    if total_size == 0:
        return [], hashlib.sha256(b'').hexdigest()

    part_count = math.ceil(total_size / part_size)
    file_digest = hashlib.sha256()
    parts = []
    with open(path, 'rb') as source:
        remaining = total_size
        for part_number in range(1, part_count + 1):
            part_limit = min(part_size, remaining)
            part_path = (
                path
                if part_count == 1
                else os.path.join(workdir, f'part-{part_number:04d}')
            )
            part_digest = hashlib.sha256()
            output_context = nullcontext(None) if part_count == 1 else open(part_path, 'wb')
            written = 0
            with output_context as output:
                while written < part_limit:
                    chunk = source.read(min(1024 * 1024, part_limit - written))
                    if not chunk:
                        raise TelegramBackupError('Backup source changed while being read')
                    file_digest.update(chunk)
                    part_digest.update(chunk)
                    if output is not None:
                        output.write(chunk)
                    written += len(chunk)
            if output is not None:
                os.chmod(part_path, 0o644)
            parts.append((part_number, part_path, written, part_digest.hexdigest()))
            remaining -= written
        if source.read(1) or os.path.getsize(path) != total_size:
            raise TelegramBackupError('Backup source changed while being read')
    return parts, file_digest.hexdigest()


def _final_groups(items: list[dict]) -> list[list[dict]]:
    groups = [items[start : start + 10] for start in range(0, len(items), 10)]
    if len(groups) > 1 and len(groups[-1]) == 1:
        groups[-1].insert(0, groups[-2].pop())
    return groups


def _backup_sources(database_path: str, media_root: str | os.PathLike[str] | None):
    sources = [{'kind': 'database', 'path': 'database.dump', 'source_path': database_path}]
    if media_root is None:
        return sources
    root = Path(media_root)
    if not root.exists():
        return sources
    original_names = _referenced_original_media_names()
    media_paths = sorted(
        (
            path for path in root.rglob('*')
            if path.is_file()
            and not path.is_symlink()
            and _is_original_media(path.relative_to(root))
            and path.relative_to(root).as_posix() in original_names
        ),
        key=lambda path: path.relative_to(root).as_posix(),
    )
    sources.extend(
        {
            'kind': 'media',
            'path': path.relative_to(root).as_posix(),
            'source_path': str(path),
        }
        for path in media_paths
    )
    return sources


def _upload_filename(kind: str, source_path: str, sequence: int, part_number: int) -> str:
    if kind == 'database':
        return f'database.dump.part-{part_number:04d}'
    basename = PurePosixPath(source_path).name or 'file'
    basename = basename[:160]
    return f'media-{sequence:08d}-{basename}.part-{part_number:04d}'


def upload_backup(
    path: str,
    *,
    source_filename: str | None = None,
    media_root: str | os.PathLike[str] | None = None,
    media_archive: str | os.PathLike[str] | None = None,
) -> TelegramBackup:
    """Upload the database first, followed by independent media files and a manifest."""
    source_filename = source_filename or 'coloring-tracker.backup'
    if media_archive is not None and media_root is not None:
        raise ValueError('Choose a media archive or separate media sources')
    sources = _backup_sources(path, media_root)
    if media_archive is not None:
        sources.append({'kind': 'media', 'path': 'media.zip', 'source_path': str(media_archive)})
    total_size = sum(os.path.getsize(item['source_path']) for item in sources)
    backup = TelegramBackup.objects.create(
        source_filename=source_filename,
        size_bytes=total_size,
        sha256='',
    )
    os.makedirs(settings.TELEGRAM_BACKUP_SHARED_DIR, exist_ok=True)
    workdir = None
    client = None
    staged_message_ids = []
    try:
        client = TelegramBotApi()
        workdir = tempfile.mkdtemp(
            prefix=f'{backup.id}-', dir=settings.TELEGRAM_BACKUP_SHARED_DIR
        )
        os.chmod(workdir, 0o755)

        file_metadata = []
        part_metadata = []
        sequence = 0
        for source_index, source in enumerate(sources, start=1):
            source_size = os.path.getsize(source['source_path'])
            source_workdir = os.path.join(workdir, f'source-{source_index:08d}')
            os.mkdir(source_workdir)
            source_parts, source_hash = _prepare_source_parts(
                source['source_path'], source_workdir, settings.TELEGRAM_BACKUP_PART_SIZE_BYTES
            )
            file_parts = []
            for part_number, part_path, part_size, part_hash in source_parts:
                sequence += 1
                filename = _upload_filename(
                    source['kind'], source['path'], sequence, part_number
                )
                part = {
                    'sequence': sequence,
                    'part_number': part_number,
                    'path': part_path,
                    'filename': filename,
                    'size_bytes': part_size,
                    'sha256': part_hash,
                    'file_id': '',
                    'message_id': None,
                    'file_unique_id': '',
                }
                file_parts.append(part)
                part_metadata.append(part)
            file_metadata.append(
                {
                    'kind': source['kind'],
                    'path': source['path'],
                    'size_bytes': source_size,
                    'sha256': source_hash,
                    'parts': file_parts,
                }
            )

        if sum(item['size_bytes'] for item in file_metadata) != backup.size_bytes:
            raise TelegramBackupError('Backup source files changed while being read')
        backup.sha256 = file_metadata[0]['sha256']

        backup.part_count = len(part_metadata)
        backup.save(update_fields=('sha256', 'part_count', 'updated_at'))

        for part in part_metadata:
            document = client.send_document(
                part['path'], filename=part['filename'], caption=''
            )
            part['file_id'] = document.file_id
            part['message_id'] = document.message_id
            part['file_unique_id'] = document.file_unique_id
            staged_message_ids.append(document.message_id)

        manifest = {
            'format': SPLIT_ARCHIVE_FORMAT if media_archive is not None else MANIFEST_FORMAT,
            'backup_id': str(backup.id),
            'source_filename': source_filename,
            'environment': settings.ENVIRONMENT,
            'size_bytes': backup.size_bytes,
            'sha256': backup.sha256,
            'part_count': backup.part_count,
            'parts': [
                {
                    'sequence': part['sequence'],
                    'part_number': part['part_number'],
                    'filename': part['filename'],
                    'size_bytes': part['size_bytes'],
                    'sha256': part['sha256'],
                    'file_id': part['file_id'],
                }
                for part in file_metadata[0]['parts']
            ],
            'files': [
                {
                    'kind': item['kind'],
                    'path': item['path'],
                    'size_bytes': item['size_bytes'],
                    'sha256': item['sha256'],
                    'parts': [
                        {
                            'sequence': part['sequence'],
                            'part_number': part['part_number'],
                            'filename': part['filename'],
                            'size_bytes': part['size_bytes'],
                            'sha256': part['sha256'],
                            'file_id': part['file_id'],
                        }
                        for part in item['parts']
                    ],
                }
                for item in file_metadata
            ],
        }
        manifest_path = os.path.join(workdir, f'{source_filename}.manifest.json')
        with open(manifest_path, 'w', encoding='utf-8', newline='\n') as manifest_file:
            json.dump(
                manifest,
                manifest_file,
                ensure_ascii=False,
                sort_keys=True,
                separators=(',', ':'),
            )
        os.chmod(manifest_path, 0o644)

        final_items = [
            {
                'path': '',
                'filename': part['filename'],
                'file_id': part['file_id'],
                'caption': '',
                'part_number': part['sequence'],
            }
            for part in part_metadata
        ]
        final_items.append(
            {
                'path': manifest_path,
                'filename': f'{source_filename}.manifest.json',
                'file_id': None,
                'caption': '-',
                'part_number': None,
            }
        )

        final_part_documents = {}
        manifest_document = None
        for group in _final_groups(final_items):
            group_documents = client.send_media_group(
                [item['path'] for item in group],
                filenames=[item['filename'] for item in group],
                file_ids=[item['file_id'] for item in group],
                captions=[item['caption'] for item in group],
            )
            for item, document in zip(group, group_documents, strict=True):
                if item['part_number'] is None:
                    manifest_document = document
                else:
                    final_part_documents[item['part_number']] = document

        if manifest_document is None or len(final_part_documents) != len(part_metadata):
            raise TelegramBackupError('Telegram final media groups returned incomplete backup')

        for message_id in staged_message_ids:
            try:
                client.delete_message(message_id)
            except TelegramBackupError:
                pass
        staged_message_ids = []

        for part in part_metadata:
            document = final_part_documents[part['sequence']]
            TelegramBackupPart.objects.create(
                backup=backup,
                part_number=part['sequence'],
                filename=part['filename'],
                size_bytes=part['size_bytes'],
                sha256=part['sha256'],
                message_id=document.message_id,
                file_id=document.file_id,
                file_unique_id=document.file_unique_id,
            )
        client.edit_message_caption(
            manifest_document.message_id,
            _file_id_caption(manifest_document.file_id),
        )
        backup.manifest_message_id = manifest_document.message_id
        backup.manifest_file_id = manifest_document.file_id
        backup.status = TelegramBackup.Status.UPLOADED
        backup.save(
            update_fields=('manifest_message_id', 'manifest_file_id', 'status', 'updated_at')
        )
        if hasattr(client, 'set_backup_command'):
            for admin_id in TELEGRAM_BACKUP_ADMIN_IDS:
                try:
                    client.set_backup_command(admin_id, backup.manifest_file_id)
                except TelegramBackupError:
                    pass
        return backup
    except Exception as error:
        backup.status = TelegramBackup.Status.FAILED
        error_message = str(error)
        token = getattr(client, 'token', None)
        if token:
            error_message = error_message.replace(token, '[redacted]')
        backup.error_message = error_message[-2000:]
        backup.save(update_fields=('status', 'error_message', 'updated_at'))
        raise
    finally:
        if client is not None:
            for message_id in staged_message_ids:
                try:
                    client.delete_message(message_id)
                except TelegramBackupError:
                    pass
        if workdir:
            shutil.rmtree(workdir, ignore_errors=True)


def _validate_manifest_file_id(file_id: object) -> str:
    max_length = TelegramBackupPart._meta.get_field('file_id').max_length
    if not isinstance(file_id, str) or not file_id or len(file_id) > max_length or any(
        char.isspace() for char in file_id
    ):
        raise TelegramBackupError('Telegram manifest contains an invalid file_id')
    return file_id


def _strict_positive_integer(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError
    return value


def _strict_nonnegative_integer(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError
    return value


def _valid_sha256(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def _safe_manifest_path(value: object) -> str:
    if not isinstance(value, str) or not value or '\\' in value:
        raise TelegramBackupError('Telegram manifest contains an unsafe file path')
    path = PurePosixPath(value)
    if not path.parts or path.is_absolute() or any(
        part in {'', '.', '..'} for part in path.parts
    ):
        raise TelegramBackupError('Telegram manifest contains an unsafe file path')
    return path.as_posix()


def load_manifest(path: str | os.PathLike[str]) -> dict:
    try:
        with open(path, encoding='utf-8') as source:
            manifest = json.load(source)
    except (OSError, json.JSONDecodeError) as error:
        raise TelegramBackupError('Telegram manifest is not valid JSON') from error

    if not isinstance(manifest, dict):
        raise TelegramBackupError('Telegram manifest has an unsupported format')
    manifest_format = manifest.get('format')
    try:
        backup_id = manifest['backup_id']
        if not isinstance(backup_id, str):
            raise ValueError
        UUID(backup_id)
        total_size = _strict_positive_integer(manifest['size_bytes'])
    except (KeyError, TypeError, ValueError) as error:
        raise TelegramBackupError('Telegram manifest has invalid backup metadata') from error
    if (
        not isinstance(manifest.get('source_filename'), str)
        or not manifest['source_filename']
        or not _valid_sha256(manifest.get('sha256'))
    ):
        raise TelegramBackupError('Telegram manifest has invalid backup metadata')

    if manifest_format == LEGACY_MANIFEST_FORMAT:
        if not isinstance(manifest.get('parts'), list) or not manifest['parts']:
            raise TelegramBackupError('Telegram manifest has invalid backup metadata')
        parts = []
        for expected_number, part in enumerate(manifest['parts'], start=1):
            if not isinstance(part, dict):
                raise TelegramBackupError('Telegram manifest contains an invalid part')
            try:
                number = _strict_positive_integer(part['part_number'])
                size = _strict_positive_integer(part['size_bytes'])
            except (KeyError, TypeError, ValueError) as error:
                raise TelegramBackupError(
                    'Telegram manifest contains invalid part metadata'
                ) from error
            if (
                number != expected_number
                or not isinstance(part.get('filename'), str)
                or not part['filename']
                or not _valid_sha256(part.get('sha256'))
            ):
                raise TelegramBackupError('Telegram manifest contains invalid part metadata')
            parts.append(
                {
                    'part_number': number,
                    'filename': part['filename'],
                    'size_bytes': size,
                    'sha256': part['sha256'],
                    'file_id': _validate_manifest_file_id(part.get('file_id')),
                }
            )
        if sum(part['size_bytes'] for part in parts) != total_size:
            raise TelegramBackupError('Telegram manifest part sizes do not match total size')
        return {
            'format': LEGACY_MANIFEST_FORMAT,
            'backup_id': backup_id,
            'source_filename': manifest['source_filename'],
            'size_bytes': total_size,
            'sha256': manifest['sha256'],
            'parts': parts,
            'part_count': len(parts),
        }

    if manifest_format not in (MANIFEST_FORMAT, SPLIT_ARCHIVE_FORMAT):
        raise TelegramBackupError('Telegram manifest has an unsupported format')
    raw_files = manifest.get('files')
    if not isinstance(raw_files, list) or not raw_files:
        raise TelegramBackupError('Telegram manifest has invalid file metadata')

    files = []
    expected_sequence = 1
    seen_media_paths = set()
    for file_index, item in enumerate(raw_files):
        if not isinstance(item, dict):
            raise TelegramBackupError('Telegram manifest contains invalid file metadata')
        kind = item.get('kind')
        relative_path = _safe_manifest_path(item.get('path'))
        try:
            file_size = _strict_nonnegative_integer(item['size_bytes'])
        except (KeyError, TypeError, ValueError) as error:
            raise TelegramBackupError('Telegram manifest contains invalid file metadata') from error
        file_hash = item.get('sha256')
        raw_parts = item.get('parts')
        if not _valid_sha256(file_hash) or not isinstance(raw_parts, list):
            raise TelegramBackupError('Telegram manifest contains invalid file metadata')

        if file_index == 0:
            if kind != 'database' or relative_path != 'database.dump' or file_size == 0:
                raise TelegramBackupError('Telegram manifest must list the database first')
        else:
            if kind != 'media' or relative_path in seen_media_paths:
                raise TelegramBackupError('Telegram manifest media order or paths are invalid')
            seen_media_paths.add(relative_path)

        parts = []
        for expected_part_number, part in enumerate(raw_parts, start=1):
            if not isinstance(part, dict):
                raise TelegramBackupError('Telegram manifest contains an invalid part')
            try:
                sequence = _strict_positive_integer(part['sequence'])
                part_number = _strict_positive_integer(part['part_number'])
                part_size = _strict_positive_integer(part['size_bytes'])
            except (KeyError, TypeError, ValueError) as error:
                raise TelegramBackupError(
                    'Telegram manifest contains invalid part metadata'
                ) from error
            if (
                sequence != expected_sequence
                or part_number != expected_part_number
                or not isinstance(part.get('filename'), str)
                or not part['filename']
                or not _valid_sha256(part.get('sha256'))
            ):
                raise TelegramBackupError('Telegram manifest contains invalid part metadata')
            parts.append(
                {
                    'sequence': sequence,
                    'part_number': part_number,
                    'filename': part['filename'],
                    'size_bytes': part_size,
                    'sha256': part['sha256'],
                    'file_id': _validate_manifest_file_id(part.get('file_id')),
                }
            )
            expected_sequence += 1

        if sum(part['size_bytes'] for part in parts) != file_size:
            if file_size != 0 or parts:
                raise TelegramBackupError('Telegram manifest file sizes do not match their parts')
        if not parts and (file_size != 0 or file_hash != hashlib.sha256(b'').hexdigest()):
            raise TelegramBackupError('Telegram manifest has an invalid empty file')
        files.append(
            {
                'kind': kind,
                'path': relative_path,
                'size_bytes': file_size,
                'sha256': file_hash,
                'parts': parts,
            }
        )

    database_file = files[0]
    if manifest_format == SPLIT_ARCHIVE_FORMAT and (
        len(files) != 2 or files[1]['path'] != 'media.zip'
    ):
        raise TelegramBackupError('Split archive manifest must contain a media ZIP')
    if (
        sum(item['size_bytes'] for item in files) != total_size
        or manifest['sha256'] != database_file['sha256']
    ):
        raise TelegramBackupError('Telegram manifest totals do not match its files')
    try:
        declared_part_count = _strict_nonnegative_integer(manifest['part_count'])
    except (KeyError, TypeError, ValueError) as error:
        raise TelegramBackupError('Telegram manifest has an invalid part count') from error
    if declared_part_count != expected_sequence - 1:
        raise TelegramBackupError('Telegram manifest part count does not match its files')
    return {
        'format': manifest_format,
        'backup_id': backup_id,
        'source_filename': manifest['source_filename'],
        'size_bytes': total_size,
        'sha256': manifest['sha256'],
        'part_count': expected_sequence - 1,
        'parts': files[0]['parts'],
        'files': files,
    }


def download_backup(backup: TelegramBackup, destination: str) -> None:
    parts = list(backup.parts.order_by('part_number'))
    if (
        backup.status != TelegramBackup.Status.UPLOADED
        or not parts
        or len(parts) != backup.part_count
        or [part.part_number for part in parts] != list(range(1, backup.part_count + 1))
    ):
        raise TelegramBackupError(f'Telegram backup {backup.id} is not complete')
    client = TelegramBotApi()
    os.makedirs(settings.TELEGRAM_BACKUP_SHARED_DIR, exist_ok=True)
    tempdir = tempfile.mkdtemp(
        prefix=f'restore-{backup.id}-', dir=settings.TELEGRAM_BACKUP_SHARED_DIR
    )
    try:
        Path(destination).parent.mkdir(parents=True, exist_ok=True)
        with open(destination, 'wb') as output:
            for part in parts:
                part_path = os.path.join(tempdir, part.filename)
                client.download_file(part.file_id, part_path)
                actual_size = os.path.getsize(part_path)
                actual_hash = sha256_file(part_path)
                if actual_size != part.size_bytes or actual_hash != part.sha256:
                    raise TelegramBackupError(
                        f'Telegram backup part {part.part_number} failed integrity check'
                    )
                with open(part_path, 'rb') as source:
                    shutil.copyfileobj(source, output, length=1024 * 1024)
        if (
            os.path.getsize(destination) != backup.size_bytes
            or sha256_file(destination) != backup.sha256
        ):
            raise TelegramBackupError(f'Telegram backup {backup.id} failed integrity check')
    finally:
        shutil.rmtree(tempdir, ignore_errors=True)


def read_backup_manifest_metadata(manifest_file_id: str) -> dict:
    """Read and validate backup summary metadata without downloading backup parts."""
    manifest_file_id = _validate_manifest_file_id(manifest_file_id)
    os.makedirs(settings.TELEGRAM_BACKUP_SHARED_DIR, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix='backup-manifest-info-', dir=settings.TELEGRAM_BACKUP_SHARED_DIR
    ) as tempdir:
        manifest_path = os.path.join(tempdir, 'manifest.json')
        TelegramBotApi().download_file(manifest_file_id, manifest_path)
        return load_manifest(manifest_path)


def _download_manifest_file(client, file_entry: dict, destination: str, tempdir: str) -> None:
    Path(destination).parent.mkdir(parents=True, exist_ok=True)
    with open(destination, 'wb') as output:
        for part in file_entry['parts']:
            part_path = os.path.join(tempdir, f"part-{part['sequence']:08d}")
            client.download_file(part['file_id'], part_path)
            if (
                os.path.getsize(part_path) != part['size_bytes']
                or sha256_file(part_path) != part['sha256']
            ):
                raise TelegramBackupError(
                    f"Telegram backup file part {part['sequence']} failed integrity check"
                )
            with open(part_path, 'rb') as source:
                shutil.copyfileobj(source, output, length=1024 * 1024)
    if (
        os.path.getsize(destination) != file_entry['size_bytes']
        or sha256_file(destination) != file_entry['sha256']
    ):
        raise TelegramBackupError(
            f"Telegram backup file {file_entry['path']} failed integrity check"
        )


def _restore_manifest_media(client, files: list[dict], media_root: Path, tempdir: str) -> None:
    media_root.mkdir(parents=True, exist_ok=True)
    root = media_root.resolve()
    for media_index, file_entry in enumerate(files):
        if file_entry['kind'] != 'media':
            continue
        target = media_root.joinpath(*PurePosixPath(file_entry['path']).parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        resolved_target = target.resolve()
        if not resolved_target.is_relative_to(root):
            raise TelegramBackupError('Telegram manifest media path escapes MEDIA_ROOT')
        staging_name = (
            f"media-{file_entry['parts'][0]['sequence']:08d}"
            if file_entry['parts']
            else f'media-empty-{media_index:08d}'
        )
        staging_path = os.path.join(tempdir, staging_name)
        _download_manifest_file(client, file_entry, staging_path, tempdir)
        target_temp = target.with_name(f'.{target.name}.restore-tmp')
        shutil.copy2(staging_path, target_temp)
        os.replace(target_temp, target)


def restore_media_archive(archive_path, media_root: Path) -> None:
    """Restore canonical media entries from a separate ZIP."""
    media_root.mkdir(parents=True, exist_ok=True)
    root = media_root.resolve()
    seen = set()
    with zipfile.ZipFile(archive_path) as archive:
        for entry in archive.infolist():
            relative = PurePosixPath(entry.filename)
            if (
                relative.is_absolute()
                or not relative.parts
                or '..' in relative.parts
                or '\\' in entry.filename
                or entry.filename in seen
                or (entry.external_attr >> 16) & 0o170000 == stat.S_IFLNK
                or not _is_original_media(Path(relative.as_posix()))
            ):
                raise TelegramBackupError('Media archive contains an unsafe entry')
            seen.add(entry.filename)
            target = root.joinpath(*relative.parts)
            if not target.resolve().is_relative_to(root):
                raise TelegramBackupError('Media archive path escapes MEDIA_ROOT')
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as output:
                temporary = Path(output.name)
                try:
                    with archive.open(entry) as source:
                        shutil.copyfileobj(source, output, length=1024 * 1024)
                except BaseException:
                    temporary.unlink(missing_ok=True)
                    raise
            try:
                temporary.chmod(0o644)
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)


def download_manifest_backup(
    manifest_file_id: str,
    destination: str,
    *,
    media_root: str | os.PathLike[str] | None = None,
    token: str | None = None,
) -> dict:
    manifest_file_id = _validate_manifest_file_id(manifest_file_id)
    client = TelegramBotApi(token=token)
    os.makedirs(settings.TELEGRAM_BACKUP_SHARED_DIR, exist_ok=True)
    tempdir = tempfile.mkdtemp(prefix='restore-manifest-', dir=settings.TELEGRAM_BACKUP_SHARED_DIR)
    try:
        manifest_path = os.path.join(tempdir, 'manifest.json')
        client.download_file(manifest_file_id, manifest_path)
        manifest = load_manifest(manifest_path)
        Path(destination).parent.mkdir(parents=True, exist_ok=True)
        if manifest['format'] == LEGACY_MANIFEST_FORMAT:
            with open(destination, 'wb') as output:
                for part in manifest['parts']:
                    part_path = os.path.join(tempdir, f"part-{part['part_number']:04d}")
                    client.download_file(part['file_id'], part_path)
                    if (
                        os.path.getsize(part_path) != part['size_bytes']
                        or sha256_file(part_path) != part['sha256']
                    ):
                        raise TelegramBackupError(
                            f"Telegram manifest part {part['part_number']} failed integrity check"
                        )
                    with open(part_path, 'rb') as source:
                        shutil.copyfileobj(source, output, length=1024 * 1024)
            if (
                os.path.getsize(destination) != manifest['size_bytes']
                or sha256_file(destination) != manifest['sha256']
            ):
                raise TelegramBackupError(
                    'Telegram manifest assembled backup failed integrity check'
                )
            return manifest

        _download_manifest_file(client, manifest['files'][0], destination, tempdir)
        if media_root is not None:
            if manifest['format'] == SPLIT_ARCHIVE_FORMAT:
                media_archive = os.path.join(tempdir, 'media.zip')
                _download_manifest_file(client, manifest['files'][1], media_archive, tempdir)
                restore_media_archive(media_archive, Path(media_root))
            else:
                _restore_manifest_media(client, manifest['files'], Path(media_root), tempdir)
        return manifest
    finally:
        shutil.rmtree(tempdir, ignore_errors=True)
