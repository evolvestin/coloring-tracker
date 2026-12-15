from django.contrib.postgres.operations import CreateExtension
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [('app', '0038_clear_default_runtime_values')]
    operations = [CreateExtension('pg_stat_statements')]
