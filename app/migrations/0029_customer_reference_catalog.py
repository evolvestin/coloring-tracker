from django.db import migrations, models
import django.db.models.deletion


MANUFACTURERS = [
    ('arrtx', 'Arrtx'), ('artly', 'Artly'), ('bia_pens', 'BIA Pens'),
    ('borrence', 'Borrence'), ('chroma_factory', 'Chroma Factory'),
    ('colorich', 'Colorich'), ('crayola', 'Crayola'), ('croma', 'Croma'),
    ('denksy', 'Denksy'), ('drugoe', 'Другое'), ('efimeso', 'Efimeso'),
    ('enmy', 'Enmy'), ('fibracolor', 'Fibracolor'), ('flysea', 'Flysea'),
    ('grabie', 'Grabie'), ('grasp', 'Grasp'), ('grasp_pens', 'Grasp Pens'),
    ('guangna', 'GuangNa'), ('guangna_120', 'GuangNa 120'),
    ('guangna_morandi', 'GuangNa Morandi'), ('guangna_pens', 'GuangNa Pens'),
    ('hdele', 'Hdele'), ('infiart', 'Infiart'), ('infiart_pens', 'Infiart pens'),
    ('jusart', 'JusArt'), ('kasimir', 'Kasimir'), ('kingart', 'Kingart'),
    ('laconile', 'Laconile'), ('languo', 'Languo'), ('languo_pens', 'Languo Pens'),
    ('lyuvie', 'Lyuvie'), ('moka', 'Moka'), ('moka_pens', 'Moka Pens'),
    ('nicety', 'Nicety'), ('noname', 'Noname'), ('nusoulra', 'Nusoulra'),
    ('other', 'OTHER'), ('pebeo', 'Pebeo'), ('posca', 'Posca'),
    ('rosymeng', 'Rosymeng'), ('rosymeng_classic', 'Rosymeng Classic'),
    ('rosymeng_pen', 'Rosymeng pen'), ('senalier', 'Senalier'),
    ('shands_pens', 'Shands Pens'), ('tooli_art', 'Tooli-Art'),
    ('wimi', 'Wimi'), ('zhipai', 'Zhipai'), ('zibeef', 'Zibeef'),
    ('unknown', 'Не указан'),
]


class Migration(migrations.Migration):
    dependencies = [('app', '0028_logentry')]

    operations = [
        migrations.CreateModel(
            name='MarkerSet',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('manufacturer', models.CharField(choices=MANUFACTURERS, max_length=32, verbose_name='Производитель')),
                ('marker_type', models.CharField(choices=[('marker', 'Маркер'), ('pen', 'Ручка')], max_length=16, verbose_name='Тип')),
                ('name', models.CharField(max_length=128, verbose_name='Серия / набор')),
            ],
            options={
                'verbose_name': 'Серия / набор маркеров',
                'verbose_name_plural': 'Серии и наборы маркеров',
                'ordering': ('manufacturer', 'name'),
            },
        ),
        migrations.AddConstraint(
            model_name='markerset',
            constraint=models.UniqueConstraint(fields=('manufacturer', 'marker_type', 'name'), name='unique_marker_set_brand_type_name'),
        ),
        migrations.AddField(
            model_name='markerset',
            name='markers',
            field=models.ManyToManyField(blank=True, related_name='sets', to='app.marker'),
        ),
        migrations.CreateModel(
            name='ReferencePagePalette',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('page_number', models.PositiveIntegerField(verbose_name='Физическая страница')),
                ('status', models.CharField(choices=[('accepted', 'Принятая легенда'), ('draft', 'Черновик')], max_length=16, verbose_name='Статус источника')),
                ('variant_name', models.CharField(blank=True, max_length=64, verbose_name='Вариант раскладки')),
                ('source_label', models.CharField(blank=True, max_length=32, verbose_name='Метка данных')),
                ('payload', models.JSONField(default=dict, verbose_name='Легенда страницы')),
                ('book', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='reference_palettes', to='app.coloringbook')),
            ],
            options={
                'verbose_name': 'Справочная легенда страницы',
                'verbose_name_plural': 'Справочные легенды страниц',
                'ordering': ('book_id', 'page_number', 'status'),
            },
        ),
        migrations.AddConstraint(
            model_name='referencepagepalette',
            constraint=models.UniqueConstraint(fields=('book', 'page_number', 'status', 'variant_name'), name='unique_reference_palette_book_page_status_variant'),
        ),
        migrations.AddField(
            model_name='marker',
            name='series',
            field=models.CharField(blank=True, max_length=128, verbose_name='Серия / набор'),
        ),
        migrations.AddField(
            model_name='marker',
            name='shade_name',
            field=models.CharField(blank=True, max_length=128, verbose_name='Название оттенка'),
        ),
        migrations.AddField(
            model_name='marker',
            name='hex_color',
            field=models.CharField(blank=True, max_length=7, verbose_name='HEX оттенка'),
        ),
        migrations.AlterField(
            model_name='marker',
            name='manufacturer',
            field=models.CharField(choices=MANUFACTURERS, default='unknown', max_length=32, verbose_name='Производитель'),
        ),
    ]
