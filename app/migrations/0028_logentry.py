import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('app', '0027_markerstock'),
    ]

    operations = [
        migrations.CreateModel(
            name='LogEntry',
            fields=[
                (
                    'id',
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name='ID',
                    ),
                ),
                (
                    'event_type',
                    models.CharField(
                        choices=[
                            ('api_request', 'Запрос API'),
                            ('page_view', 'Открытие раздела'),
                            ('webapp_open', 'Открытие WebApp'),
                        ],
                        max_length=24,
                        verbose_name='Тип события',
                    ),
                ),
                ('action', models.CharField(max_length=255, verbose_name='Маршрут')),
                ('method', models.CharField(max_length=10, verbose_name='Метод')),
                ('status_code', models.PositiveSmallIntegerField(verbose_name='HTTP-статус')),
                (
                    'duration_ms',
                    models.PositiveIntegerField(default=0, verbose_name='Длительность, мс'),
                ),
                ('created_at', models.DateTimeField(auto_now_add=True, verbose_name='Время')),
                (
                    'user',
                    models.ForeignKey(
                        blank=True,
                        db_index=False,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name='log_entries',
                        to='app.trackeruser',
                        verbose_name='Пользователь',
                    ),
                ),
            ],
            options={
                'verbose_name': 'Запись журнала',
                'verbose_name_plural': 'Журнал действий пользователей',
                'ordering': ('-created_at',),
            },
        ),
        migrations.AddIndex(
            model_name='logentry',
            index=models.Index(fields=['created_at', 'status_code'], name='log_created_status_idx'),
        ),
        migrations.AddIndex(
            model_name='logentry',
            index=models.Index(fields=['user', '-created_at'], name='log_user_created_idx'),
        ),
    ]
