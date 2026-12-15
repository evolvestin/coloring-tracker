from django.db import migrations


DEFAULTS = {
    'TELEGRAM_BACKUP_ENABLED': False,
    'TELEGRAM_STARS_ENABLED': False,
    'TELEGRAM_SUGGESTIONS_CHAT_ID': '',
}


def _is_default(setting, raw, default):
    if raw == '':
        return True
    if setting.value_type == 'boolean':
        return (raw.strip().lower() in {'1', 'true', 'yes', 'on'}) == default
    if setting.value_type == 'integer':
        return int(raw) == default
    return raw == default


def clear_default_runtime_values(apps, schema_editor):
    RuntimeSetting = apps.get_model('app', 'RuntimeSetting')
    alias = schema_editor.connection.alias
    queryset = RuntimeSetting.objects.using(alias).filter(key__in=DEFAULTS)
    for setting in queryset:
        default = DEFAULTS[setting.key]
        fields_to_update = []
        for field in ('production_value', 'development_value'):
            value = getattr(setting, field)
            try:
                matches_default = _is_default(setting, value, default)
            except (TypeError, ValueError):
                continue
            if matches_default and value != '':
                setattr(setting, field, '')
                fields_to_update.append(field)
        if fields_to_update:
            setting.save(using=alias, update_fields=fields_to_update)
        if not setting.production_value and not setting.development_value:
            setting.delete(using=alias)


class Migration(migrations.Migration):
    dependencies = [('app', '0037_remove_default_runtime_settings')]

    operations = [
        migrations.RunPython(clear_default_runtime_values, migrations.RunPython.noop)
    ]
