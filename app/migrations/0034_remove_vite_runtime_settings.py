from django.db import migrations


def remove_vite_settings(apps, schema_editor):
    RuntimeSetting = apps.get_model('app', 'RuntimeSetting')
    RuntimeSetting.objects.using(schema_editor.connection.alias).filter(
        key__in=('VITE_DEV_MODE', 'VITE_DEV_SERVER_HOST', 'VITE_DEV_SERVER_PORT')
    ).delete()


class Migration(migrations.Migration):
    dependencies = [('app', '0033_alter_runtimesetting_value_type')]

    operations = [migrations.RunPython(remove_vite_settings, migrations.RunPython.noop)]
