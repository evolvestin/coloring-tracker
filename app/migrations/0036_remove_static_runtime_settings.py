from django.db import migrations


STATIC_RUNTIME_SETTING_KEYS = (
    'DJANGO_CSRF_TRUSTED_ORIGINS',
    'DJANGO_SECRET_KEY',
    'POSTGRES_DB',
    'POSTGRES_HOST',
    'POSTGRES_PASSWORD',
    'POSTGRES_PORT',
    'POSTGRES_USER',
    'TELEGRAM_API_HASH',
    'TELEGRAM_API_ID',
    'TELEGRAM_STARS_TEST_MODE',
    'WEB_PORT',
)


def remove_static_runtime_settings(apps, schema_editor):
    RuntimeSetting = apps.get_model('app', 'RuntimeSetting')
    RuntimeSetting.objects.using(schema_editor.connection.alias).filter(
        key__in=STATIC_RUNTIME_SETTING_KEYS
    ).delete()


class Migration(migrations.Migration):
    dependencies = [('app', '0035_remove_superuser_runtime_settings')]

    operations = [
        migrations.RunPython(remove_static_runtime_settings, migrations.RunPython.noop)
    ]
