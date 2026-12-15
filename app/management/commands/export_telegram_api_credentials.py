import os
import re
import tempfile
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from app.telegram_api_credentials import runtime_telegram_api_credentials


class Command(BaseCommand):
    help = 'Write Telegram Bot API credentials from PostgreSQL to a private runtime file.'

    def add_arguments(self, parser):
        parser.add_argument('--output', required=True)

    def handle(self, *args, **options):
        api_id, api_hash = runtime_telegram_api_credentials()
        if not api_id.isdigit() or not re.fullmatch(r'[0-9a-fA-F]{32}', api_hash):
            raise CommandError('Telegram Bot API credentials are unavailable in PostgreSQL')

        output_path = Path(options['output'])
        output_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(output_path.parent, 0o700)
        fd, temp_path = tempfile.mkstemp(prefix='.credentials-', dir=output_path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, 'w', encoding='ascii', newline='\n') as output:
                output.write(f'TELEGRAM_API_ID={api_id}\n')
                output.write(f'TELEGRAM_API_HASH={api_hash}\n')
            os.replace(temp_path, output_path)
            os.chmod(output_path, 0o600)
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
        self.stdout.write('Telegram Bot API credentials exported from PostgreSQL.')
