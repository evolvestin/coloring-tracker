import os
import re

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from app.models import RuntimeSetting
from app.telegram_api_credentials import (
    TELEGRAM_API_HASH_KEY,
    TELEGRAM_API_ID_KEY,
    sync_telegram_api_credentials_to_postgres_role,
)


class Command(BaseCommand):
    help = 'Import Telegram Bot API credentials from .env into secret runtime settings once.'

    def handle(self, *args, **options):
        api_id = os.getenv(TELEGRAM_API_ID_KEY, '').strip()
        api_hash = os.getenv(TELEGRAM_API_HASH_KEY, '').strip()
        if not api_id.isdigit() or not re.fullmatch(r'[0-9a-fA-F]{32}', api_hash):
            raise CommandError('Telegram Bot API credentials are missing or invalid')

        environment_field = (
            'development_value' if settings.ENVIRONMENT == 'DEV' else 'production_value'
        )
        defaults = {
            environment_field: '',
            'value_type': RuntimeSetting.ValueType.STRING,
            'is_secret': True,
            'description': 'Credentials for the local Telegram Bot API server',
        }
        api_id_setting, _ = RuntimeSetting.objects.get_or_create(
            key=TELEGRAM_API_ID_KEY, defaults=defaults
        )
        api_hash_setting, _ = RuntimeSetting.objects.get_or_create(
            key=TELEGRAM_API_HASH_KEY, defaults=defaults
        )
        for setting, value in ((api_id_setting, api_id), (api_hash_setting, api_hash)):
            setattr(setting, environment_field, value)
            setting.value_type = RuntimeSetting.ValueType.STRING
            setting.is_secret = True
            setting.description = 'Credentials for the local Telegram Bot API server'
            setting.save()

        sync_telegram_api_credentials_to_postgres_role(api_id, api_hash)
        self.stdout.write('Telegram Bot API credentials stored as secret runtime settings.')
