from app.models import RuntimeSetting


# These settings use their code defaults in DEV. The production overrides stay
# database-backed, but a default-only local database should not be queried.
DEV_DEFAULT_SETTING_KEYS = frozenset(
    {
        'TELEGRAM_BACKUP_ENABLED',
        'TELEGRAM_STARS_ENABLED',
        'TELEGRAM_SUGGESTIONS_CHAT_ID',
    }
)


def get_runtime_setting(key, default='', *, environment=None):
    """Read an override, or return the code default without a DB lookup in DEV."""
    from django.conf import settings

    environment = environment or settings.ENVIRONMENT
    if environment == 'DEV' and key in DEV_DEFAULT_SETTING_KEYS:
        return default
    setting = RuntimeSetting.objects.filter(key=key).first()
    if setting is None:
        return default
    if not setting.value_for_environment(environment):
        return default
    return setting.typed_value(environment)
