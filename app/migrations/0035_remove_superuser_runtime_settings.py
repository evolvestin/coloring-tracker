from django.db import migrations


def remove_superuser_settings(apps, schema_editor):
    RuntimeSetting = apps.get_model('app', 'RuntimeSetting')
    RuntimeSetting.objects.using(schema_editor.connection.alias).filter(
        key__in=(
            'DJANGO_SUPERUSER_USERNAME',
            'DJANGO_SUPERUSER_EMAIL',
            'DJANGO_SUPERUSER_PASSWORD',
        )
    ).delete()


class Migration(migrations.Migration):
    dependencies = [('app', '0034_remove_vite_runtime_settings')]

    operations = [migrations.RunPython(remove_superuser_settings, migrations.RunPython.noop)]
