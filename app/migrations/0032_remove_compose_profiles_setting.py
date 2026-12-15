from django.db import migrations


def remove_obsolete_environment_rows(apps, schema_editor):
    RuntimeSetting = apps.get_model('app', 'RuntimeSetting')
    RuntimeSetting.objects.using(schema_editor.connection.alias).filter(
        key__in=('COMPOSE_PROFILES', 'DJANGO_DEBUG')
    ).delete()


class Migration(migrations.Migration):
    dependencies = [('app', '0031_runtimesetting')]

    operations = [
        migrations.RunPython(remove_obsolete_environment_rows, migrations.RunPython.noop),
    ]
