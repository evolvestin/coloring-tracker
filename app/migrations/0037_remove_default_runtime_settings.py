from django.db import migrations


DEFAULTS = {
    'TELEGRAM_BACKUP_ENABLED': False,
    'TELEGRAM_STARS_ENABLED': False,
    'TELEGRAM_SUGGESTIONS_CHAT_ID': '',
}


def _typed_value(setting, raw):
    if setting.value_type == 'boolean':
        return raw.strip().lower() in {'1', 'true', 'yes', 'on'}
    if setting.value_type == 'integer':
        return int(raw)
    return raw


def _effective_value(setting, environment, default):
    raw = (
        setting.development_value
        if environment == 'DEV'
        else setting.production_value
    )
    if raw == '':
        return default
    return _typed_value(setting, raw)


def remove_default_runtime_settings(apps, schema_editor):
    RuntimeSetting = apps.get_model('app', 'RuntimeSetting')
    queryset = RuntimeSetting.objects.using(schema_editor.connection.alias).filter(
        key__in=DEFAULTS
    )
    for setting in queryset:
        default = DEFAULTS[setting.key]
        try:
            production_value = _effective_value(setting, 'PROD', default)
            development_value = _effective_value(setting, 'DEV', default)
        except (TypeError, ValueError):
            continue
        if production_value == default and development_value == default:
            setting.delete(using=schema_editor.connection.alias)


class Migration(migrations.Migration):
    dependencies = [('app', '0036_remove_static_runtime_settings')]

    operations = [
        migrations.RunPython(remove_default_runtime_settings, migrations.RunPython.noop)
    ]
