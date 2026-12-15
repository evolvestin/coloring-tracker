from django.conf import settings
from django.db import connections
from django.db.utils import DatabaseError

from app.models import RuntimeSetting


TELEGRAM_API_ID_KEY = 'TELEGRAM_API_ID'
TELEGRAM_API_HASH_KEY = 'TELEGRAM_API_HASH'
TELEGRAM_API_SETTING_KEYS = frozenset({TELEGRAM_API_ID_KEY, TELEGRAM_API_HASH_KEY})


def runtime_telegram_api_credentials():
    values = {}
    try:
        rows = RuntimeSetting.objects.filter(key__in=TELEGRAM_API_SETTING_KEYS)
        values = {row.key: row.value_for_environment(settings.ENVIRONMENT).strip() for row in rows}
    except DatabaseError:
        # The application database may be empty while a restore is bootstrapping.
        values = {}

    api_id = values.get(TELEGRAM_API_ID_KEY, '')
    api_hash = values.get(TELEGRAM_API_HASH_KEY, '')
    if api_id and api_hash:
        return api_id, api_hash

    with connections['bootstrap'].cursor() as cursor:
        cursor.execute(
            "SELECT current_setting('app.telegram_api_id', true), "
            "current_setting('app.telegram_api_hash', true)"
        )
        bootstrap_id, bootstrap_hash = cursor.fetchone()
    return (api_id or bootstrap_id or '').strip(), (api_hash or bootstrap_hash or '').strip()


def sync_telegram_api_credentials_to_postgres_role(api_id, api_hash):
    connection = connections['bootstrap']
    role = connection.ops.quote_name('user')
    with connection.cursor() as cursor:
        for setting_name, value in (
            ('app.telegram_api_id', api_id),
            ('app.telegram_api_hash', api_hash),
        ):
            cursor.execute('SELECT quote_literal(%s)', [value])
            literal = cursor.fetchone()[0]
            cursor.execute(f'ALTER ROLE {role} SET {setting_name} TO {literal}')


def sync_runtime_telegram_api_credentials_to_postgres_role():
    values = {
        row.key: row.value_for_environment(settings.ENVIRONMENT).strip()
        for row in RuntimeSetting.objects.filter(key__in=TELEGRAM_API_SETTING_KEYS)
    }
    api_id = values.get(TELEGRAM_API_ID_KEY, '')
    api_hash = values.get(TELEGRAM_API_HASH_KEY, '')
    if api_id and api_hash:
        sync_telegram_api_credentials_to_postgres_role(api_id, api_hash)
