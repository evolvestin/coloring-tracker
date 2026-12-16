import uuid

from django.core.exceptions import ValidationError
from django.db import models

from app.marker_constants import MARKER_MANUFACTURER_CHOICES, MARKER_TYPES

FLOWER_ICONS = (
    '🌸',
    '🌷',
    '🌹',
    '🌺',
    '🌻',
    '🌼',
    '💐',
    '🏵️',
    '🪻',
    '🪷',
    '🥀',
    '🌾',
    '💮',
    '🪴',
    '☘️',
    '🍀',
    '🪺',
    '🌿',
    '🍃',
    '🦋',
    '🌱',
    '🌲',
    '🌳',
    '🌴',
    '🌵',
    '🎋',
    '🎍',
    '🍁',
    '🍂',
    '🍄',
    '🌰',
    '🐶',
    '🐱',
    '🐭',
    '🐹',
    '🐰',
    '🦊',
    '🐻',
    '🐼',
    '🐨',
    '🐯',
    '🦁',
    '🐮',
    '🐷',
    '🐸',
    '🐵',
    '🙈',
    '🙉',
    '🙊',
    '🐔',
    '🐧',
    '🐦',
    '🦄',
    '🐝',
    '🐞',
    '🐢',
    '🐍',
    '🦎',
    '🐙',
    '🦀',
    '🐳',
    '🐬',
    '🐠',
    '🐟',
    '🦈',
    '🐊',
    '🦖',
    '🦕',
    '🌈',
    '☀️',
    '🌙',
    '⭐',
)
FLOWER_ICON_CHOICES = [(icon, icon) for icon in FLOWER_ICONS]


class TimestampedModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class TrackerUser(TimestampedModel):
    telegram_id = models.BigIntegerField('Telegram ID', unique=True, null=True, blank=True)
    session_key = models.CharField(max_length=64, unique=True, null=True, blank=True)
    username = models.CharField('Username', max_length=255, blank=True)
    display_name = models.CharField('Имя', max_length=255, blank=True)
    photo_url = models.URLField('Аватар', max_length=500, blank=True)
    marker_palette_import_allowed = models.BooleanField(
        'Разрешать импорт палитр',
        default=True,
        help_text='Другие пользователи смогут импортировать палитры этого пользователя.',
    )
    marker_creation_blocked = models.BooleanField(
        'Запретить создание новых маркеров',
        default=False,
        help_text='Пользователь сможет пользоваться каталогом, но не сможет добавлять новые позиции.',
    )
    webapp_viewport_width = models.PositiveIntegerField('Ширина WebApp', null=True, blank=True)
    webapp_viewport_height = models.PositiveIntegerField('Высота WebApp', null=True, blank=True)

    class Meta:
        verbose_name = 'Пользователь трекера'
        verbose_name_plural = 'Пользователи трекера'

    def __str__(self):
        return self.display_name or self.username or str(self.telegram_id or self.pk)


class LogEntry(models.Model):
    EVENT_API_REQUEST = 'api_request'
    EVENT_PAGE_VIEW = 'page_view'
    EVENT_WEBAPP_OPEN = 'webapp_open'
    EVENT_TELEGRAM_ACTION = 'telegram_action'
    EVENT_CHOICES = (
        (EVENT_API_REQUEST, 'Запрос API'),
        (EVENT_PAGE_VIEW, 'Открытие раздела'),
        (EVENT_WEBAPP_OPEN, 'Открытие WebApp'),
        (EVENT_TELEGRAM_ACTION, 'Действие в Telegram-боте'),
    )

    user = models.ForeignKey(
        TrackerUser,
        on_delete=models.SET_NULL,
        related_name='log_entries',
        null=True,
        blank=True,
        db_index=False,
        verbose_name='Пользователь',
    )
    event_type = models.CharField('Тип события', max_length=24, choices=EVENT_CHOICES)
    action = models.CharField('Маршрут', max_length=255)
    method = models.CharField('Метод', max_length=10)
    status_code = models.PositiveSmallIntegerField('HTTP-статус')
    duration_ms = models.PositiveIntegerField('Длительность, мс', default=0)
    created_at = models.DateTimeField('Время', auto_now_add=True)

    class Meta:
        verbose_name = 'Запись журнала'
        verbose_name_plural = 'Журнал действий пользователей'
        ordering = ('-created_at',)
        indexes = [
            models.Index(fields=('created_at', 'status_code'), name='log_created_status_idx'),
            models.Index(fields=('user', '-created_at'), name='log_user_created_idx'),
        ]

    def __str__(self):
        return f'{self.created_at:%Y-%m-%d %H:%M:%S} · {self.action} · {self.status_code}'


class HealthUserPopulationAggregate(models.Model):
    """Small counters used by the fast operational health endpoint."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    users_total = models.PositiveBigIntegerField(default=0)
    telegram_users_total = models.PositiveBigIntegerField(default=0)
    guest_users_total = models.PositiveBigIntegerField(default=0)
    users_active_24h = models.PositiveBigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)


class HealthUserActivity(models.Model):
    """One rolling activity row per tracker user, independent of request volume."""

    user = models.OneToOneField(
        TrackerUser,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name='health_activity',
    )
    last_seen_at = models.DateTimeField()
    active_24h = models.BooleanField(default=True)

    class Meta:
        indexes = [
            models.Index(
                fields=('active_24h', 'last_seen_at'),
                name='health_user_active_seen_idx',
            ),
        ]


class PostgresQueryStatState(models.Model):
    """Most recent pg_stat_statements counters for each normalized query."""

    database_oid = models.BigIntegerField()
    user_oid = models.BigIntegerField()
    query_id = models.BigIntegerField()
    is_toplevel = models.BooleanField(default=True)
    query = models.TextField(blank=True)
    counters = models.JSONField(default=dict)
    observed_at = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=('database_oid', 'user_oid', 'query_id', 'is_toplevel'),
                name='uniq_pg_query_stat_identity',
            ),
        ]


class PostgresQuerySample(models.Model):
    """Interval deltas from PostgreSQL's normalized statement counters."""

    sampled_at = models.DateTimeField(db_index=True)
    database_name = models.CharField(max_length=128)
    user_name = models.CharField(max_length=128)
    query_id = models.BigIntegerField()
    is_toplevel = models.BooleanField(default=True)
    query = models.TextField(blank=True)
    calls = models.BigIntegerField(default=0)
    execution_time_ms = models.FloatField(default=0)
    rows = models.BigIntegerField(default=0)
    shared_blks_hit = models.BigIntegerField(default=0)
    shared_blks_read = models.BigIntegerField(default=0)
    temp_blks_read = models.BigIntegerField(default=0)
    temp_blks_written = models.BigIntegerField(default=0)
    wal_bytes = models.BigIntegerField(default=0)

    class Meta:
        ordering = ('-sampled_at',)
        indexes = [
            models.Index(fields=('query_id', '-sampled_at'), name='pg_query_sample_query_idx'),
        ]


class PostgresLoadSample(models.Model):
    """Periodic snapshot of PostgreSQL, Redis, and Celery queue load."""

    sampled_at = models.DateTimeField(db_index=True)
    metrics = models.JSONField(default=dict)

    class Meta:
        ordering = ('-sampled_at',)


class ColoringBook(TimestampedModel):
    """A catalogue book or a private book created by one tracker user."""

    title = models.CharField('Название', max_length=255)
    owner = models.ForeignKey(
        TrackerUser,
        on_delete=models.CASCADE,
        related_name='personal_coloring_books',
        null=True,
        blank=True,
        verbose_name='Владелец личной раскраски',
    )
    author = models.CharField('Автор', max_length=255, blank=True)
    publisher = models.CharField('Издательство', max_length=255, blank=True)
    cover = models.ImageField('Обложка', upload_to='books/covers/', blank=True)
    cover_original = models.ImageField(
        'Исходник обложки', upload_to='books/cover-originals/', blank=True
    )
    cover_preview = models.ImageField(
        'Превью обложки', upload_to='books/cover-previews/', blank=True, editable=False
    )
    description = models.TextField('Описание', blank=True)
    is_published = models.BooleanField('Опубликована', default=True)
    report_icon = models.CharField(
        'Значок в отчёте', max_length=8, choices=FLOWER_ICON_CHOICES, blank=True
    )

    class Meta:
        verbose_name = 'Раскраска'
        verbose_name_plural = 'Раскраски'
        ordering = ('title',)

    def __str__(self):
        return self.title

    @property
    def is_personal(self):
        return self.owner_id is not None

    @property
    def total_pages_count(self):
        return sum(p.page_count for p in self.pages.all())

    @property
    def total_works_count(self):
        """Number of trackable works; a spread is one work."""
        return self.pages.count()

    @property
    def spreads_count(self):
        return sum(1 for p in self.pages.all() if p.spread_end)


class ColoringPage(TimestampedModel):
    """One work; a spread is represented by one record with spread_end set."""

    book = models.ForeignKey(ColoringBook, on_delete=models.CASCADE, related_name='pages')
    number = models.PositiveIntegerField('Первая страница')
    spread_end = models.PositiveIntegerField('Последняя страница разворота', null=True, blank=True)
    title = models.CharField('Подпись', max_length=255, blank=True)

    class Meta:
        verbose_name = 'Страница / разворот'
        verbose_name_plural = 'Страницы / развороты'
        ordering = ('number',)
        constraints = [
            models.UniqueConstraint(fields=('book', 'number'), name='unique_coloring_page')
        ]

    @property
    def page_count(self):
        return (self.spread_end - self.number + 1) if self.spread_end else 1

    @property
    def label(self):
        return f'{self.number}–{self.spread_end}' if self.spread_end else str(self.number)

    def __str__(self):
        return f'{self.book}: {self.label}'

    def clean(self):
        super().clean()
        if self.spread_end and self.spread_end <= self.number:
            raise ValidationError({'spread_end': 'Последняя страница должна быть больше первой.'})


class ReferencePagePalette(TimestampedModel):
    """Imported page reference data, separate from users' shareable palettes."""

    STATUS_ACCEPTED = 'accepted'
    STATUS_DRAFT = 'draft'
    STATUS_CHOICES = (
        (STATUS_ACCEPTED, 'Принятая легенда'),
        (STATUS_DRAFT, 'Черновик'),
    )

    book = models.ForeignKey(ColoringBook, on_delete=models.CASCADE, related_name='reference_palettes')
    page_number = models.PositiveIntegerField('Физическая страница')
    status = models.CharField('Статус источника', max_length=16, choices=STATUS_CHOICES)
    variant_name = models.CharField('Вариант раскладки', max_length=64, blank=True)
    source_label = models.CharField('Метка данных', max_length=32, blank=True)
    payload = models.JSONField('Легенда страницы', default=dict)

    class Meta:
        verbose_name = 'Справочная легенда страницы'
        verbose_name_plural = 'Справочные легенды страниц'
        ordering = ('book_id', 'page_number', 'status')
        constraints = [
            models.UniqueConstraint(
                fields=('book', 'page_number', 'status', 'variant_name'),
                name='unique_reference_palette_book_page_status_variant',
            )
        ]

    def __str__(self):
        return f'{self.book}: стр. {self.page_number} · {self.get_status_display()}'


class UserBook(TimestampedModel):
    book = models.ForeignKey(ColoringBook, on_delete=models.CASCADE, related_name='user_books')
    user = models.ForeignKey(TrackerUser, on_delete=models.CASCADE, related_name='books')

    class Meta:
        verbose_name = 'Раскраска пользователя'
        verbose_name_plural = 'Раскраски пользователей'
        constraints = [
            models.UniqueConstraint(fields=('book', 'user'), name='unique_user_coloring_book')
        ]

    def __str__(self):
        return str(self.book)


class ColoringWork(TimestampedModel):
    user_book = models.ForeignKey(UserBook, on_delete=models.CASCADE, related_name='works')
    page = models.ForeignKey(ColoringPage, on_delete=models.CASCADE, related_name='works')
    completed_at = models.DateField('Дата завершения', auto_now_add=True)
    note = models.CharField('Заметка', max_length=500, blank=True)
    hide_in_report = models.BooleanField('Не отображать в статистике', default=False)

    class Meta:
        verbose_name = 'Раскрашенная работа'
        verbose_name_plural = 'Раскрашенные работы'
        constraints = [
            models.UniqueConstraint(fields=('user_book', 'page'), name='unique_coloring_work')
        ]


class RandomizerRun(TimestampedModel):
    """A server-side randomizer launch and the page it selected."""

    user = models.ForeignKey(TrackerUser, on_delete=models.CASCADE, related_name='randomizer_runs')
    user_book = models.ForeignKey(
        UserBook,
        on_delete=models.CASCADE,
        related_name='randomizer_runs',
        null=True,
        blank=True,
    )
    page = models.ForeignKey(ColoringPage, on_delete=models.CASCADE, related_name='randomizer_runs')

    class Meta:
        verbose_name = 'Запуск рандомизатора'
        verbose_name_plural = 'Запуски рандомизатора'
        ordering = ('-created_at',)


class ColoringPagePhoto(TimestampedModel):
    """A user's photo of a page, kept even if its completion mark is removed."""

    user_book = models.ForeignKey(UserBook, on_delete=models.CASCADE, related_name='page_photos')
    page = models.ForeignKey(ColoringPage, on_delete=models.CASCADE, related_name='page_photos')
    image = models.ImageField('Фото работы', upload_to='works/%Y/%m/')
    original_image = models.ImageField(
        'Исходник фото работы', upload_to='works/originals/%Y/%m/', blank=True
    )

    class Meta:
        verbose_name = 'Фото работы'
        verbose_name_plural = 'Фотографии работ'
        constraints = [
            models.UniqueConstraint(fields=('user_book', 'page'), name='unique_coloring_page_photo')
        ]

    def __str__(self):
        return f'{self.user_book}: стр. {self.page.label}'


class ColoringColorCode(TimestampedModel):
    """A user's palette reference for a page, independent from its completion."""

    user_book = models.ForeignKey(UserBook, on_delete=models.CASCADE, related_name='color_codes')
    page = models.ForeignKey(ColoringPage, on_delete=models.CASCADE, related_name='color_codes')
    image = models.ImageField('Цветовой код', upload_to='color-codes/%Y/%m/')
    original_image = models.ImageField(
        'Исходник цветового кода', upload_to='color-codes/originals/%Y/%m/', blank=True
    )

    class Meta:
        verbose_name = 'Цветовой код'
        verbose_name_plural = 'Цветовые коды'
        constraints = [
            models.UniqueConstraint(fields=('user_book', 'page'), name='unique_coloring_color_code')
        ]

    def __str__(self):
        return f'{self.user_book}: стр. {self.page.label}'


class Marker(TimestampedModel):
    """Shared consumable directory entry, identified by type, maker and number."""

    symbol = models.CharField('Базовый значок', max_length=32, blank=True)
    number = models.CharField('Номер', max_length=64)
    series = models.CharField('Серия / набор', max_length=128, blank=True)
    shade_name = models.CharField('Название оттенка', max_length=128, blank=True)
    hex_color = models.CharField('HEX оттенка', max_length=7, blank=True)
    manufacturer = models.CharField(
        'Производитель', max_length=32, choices=MARKER_MANUFACTURER_CHOICES, default='unknown'
    )
    marker_type = models.CharField('Тип', max_length=16, choices=MARKER_TYPES, default='marker')
    created_by = models.ForeignKey(
        TrackerUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_markers',
    )
    is_hidden = models.BooleanField(
        'Скрыт из пользовательского каталога',
        default=False,
        help_text='Скрывает позицию из поиска; старые палитры и история сохраняются.',
    )

    class Meta:
        verbose_name = 'Маркер или ручка'
        verbose_name_plural = 'Маркеры и ручки'
        ordering = ('manufacturer', 'marker_type', 'number', 'symbol')
        constraints = [
            models.UniqueConstraint(
                fields=('manufacturer', 'marker_type', 'number'),
                name='unique_marker_type_manufacturer_number',
            )
        ]

    def __str__(self):
        return f'{self.get_manufacturer_display()} {self.symbol} {self.number}'.strip()


class MarkerSet(TimestampedModel):
    """A catalogued product line or set, optionally linked to its shade entries."""

    manufacturer = models.CharField(
        'Производитель', max_length=32, choices=MARKER_MANUFACTURER_CHOICES
    )
    marker_type = models.CharField('Тип', max_length=16, choices=MARKER_TYPES)
    name = models.CharField('Серия / набор', max_length=128)
    markers = models.ManyToManyField(Marker, related_name='sets', blank=True)

    class Meta:
        verbose_name = 'Серия / набор маркеров'
        verbose_name_plural = 'Серии и наборы маркеров'
        ordering = ('manufacturer', 'name')
        constraints = [
            models.UniqueConstraint(
                fields=('manufacturer', 'marker_type', 'name'),
                name='unique_marker_set_brand_type_name',
            )
        ]

    def __str__(self):
        return f'{self.get_manufacturer_display()} · {self.name}'


class MarkerPalette(TimestampedModel):
    """A user's palette for one drawing; sharing is controlled per palette."""

    user_book = models.ForeignKey(UserBook, on_delete=models.CASCADE, related_name='marker_palettes')
    page = models.ForeignKey(ColoringPage, on_delete=models.CASCADE, related_name='marker_palettes')
    allow_import = models.BooleanField('Разрешать импорт этой палитры', default=True)
    fingerprint = models.CharField('Отпечаток палитры', max_length=64)
    imported_from = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='imports',
        verbose_name='Скопирована из',
    )

    class Meta:
        verbose_name = 'Палитра маркеров'
        verbose_name_plural = 'Палитры маркеров'
        ordering = ('-created_at',)
        constraints = [
            models.UniqueConstraint(
                fields=('user_book', 'page'), name='unique_marker_palette_user_page'
            )
        ]

    def __str__(self):
        return f'{self.user_book}: стр. {self.page.label}'


class MarkerPaletteItem(TimestampedModel):
    """One marker used in a palette. Intensity is optional and intentionally coarse."""

    USAGE_LITTLE = 'little'
    USAGE_MEDIUM = 'medium'
    USAGE_MUCH = 'much'
    USAGE_CHOICES = (
        (USAGE_LITTLE, 'Немного'),
        (USAGE_MEDIUM, 'Средне'),
        (USAGE_MUCH, 'Много'),
    )
    palette = models.ForeignKey(MarkerPalette, on_delete=models.CASCADE, related_name='items')
    marker = models.ForeignKey(Marker, on_delete=models.PROTECT, related_name='palette_items')
    symbol = models.CharField('Значок в палитре', max_length=32)
    usage_level = models.CharField(
        'Сколько ушло', max_length=16, choices=USAGE_CHOICES, blank=True
    )
    position = models.PositiveIntegerField('Порядок', default=0)

    class Meta:
        verbose_name = 'Маркер в палитре'
        verbose_name_plural = 'Маркеры в палитрах'
        ordering = ('position', 'pk')
        constraints = [
            models.UniqueConstraint(fields=('palette', 'marker'), name='unique_palette_marker')
        ]


class MarkerStock(TimestampedModel):
    """A user's current count of each consumable, independent of drawing palettes."""

    user = models.ForeignKey(TrackerUser, on_delete=models.CASCADE, related_name='marker_stock')
    marker = models.ForeignKey(Marker, on_delete=models.PROTECT, related_name='user_stock')
    quantity = models.PositiveIntegerField('Количество')

    class Meta:
        verbose_name = 'Запас маркера'
        verbose_name_plural = 'Запасы маркеров'
        ordering = ('marker__manufacturer', 'marker__marker_type', 'marker__number')
        constraints = [
            models.UniqueConstraint(fields=('user', 'marker'), name='unique_user_marker_stock')
        ]

    def __str__(self):
        return f'{self.user} — {self.marker}: {self.quantity}'


class ColoringSuggestion(TimestampedModel):
    """A catalogue suggestion submitted by a Telegram user."""

    user = models.ForeignKey(TrackerUser, on_delete=models.PROTECT, related_name='suggestions')
    title = models.CharField('Название раскраски', max_length=500)
    source_text = models.TextField('Ссылка или источник', blank=True)
    fingerprint = models.CharField('Отпечаток', max_length=64)
    notification_sent_at = models.DateTimeField('Уведомление отправлено', null=True, blank=True)
    notification_error = models.TextField('Ошибка уведомления', blank=True)
    moderation_chat_id = models.BigIntegerField(
        'ID группы модераторов', null=True, blank=True, db_index=True
    )
    moderation_message_id = models.PositiveBigIntegerField(
        'ID сообщения в группе модераторов', null=True, blank=True
    )
    admin_reply = models.TextField('Ответ пользователю', blank=True)
    reply_sent_at = models.DateTimeField('Ответ отправлен', null=True, blank=True)
    reply_error = models.TextField('Ошибка ответа', blank=True)

    class Meta:
        verbose_name = 'Предложение раскраски'
        verbose_name_plural = 'Предложения раскрасок'
        ordering = ('-created_at',)
        constraints = [
            models.UniqueConstraint(
                fields=('user', 'fingerprint'), name='unique_user_coloring_suggestion'
            )
        ]

    def __str__(self):
        return f'{self.title} — {self.user}'


class StarDonation(TimestampedModel):
    """A Telegram Stars donation invoice and its server-side receipt."""

    STATUS_PENDING = 'pending'
    STATUS_SUCCEEDED = 'succeeded'
    STATUS_FAILED = 'failed'
    STATUS_CHOICES = (
        (STATUS_PENDING, 'Ожидает оплаты'),
        (STATUS_SUCCEEDED, 'Оплачен'),
        (STATUS_FAILED, 'Ошибка'),
    )

    user = models.ForeignKey(TrackerUser, on_delete=models.PROTECT, related_name='star_donations')
    amount = models.PositiveIntegerField('Сумма, Stars')
    payload = models.CharField(
        'Платёжный payload',
        max_length=128,
        unique=True,
        default=uuid.uuid4,
        editable=False,
    )
    status = models.CharField(
        'Статус', max_length=16, choices=STATUS_CHOICES, default=STATUS_PENDING
    )
    is_test = models.BooleanField('Тестовый платёж', default=False)
    invoice_url = models.URLField('Ссылка на invoice', max_length=1000, blank=True)
    telegram_payment_charge_id = models.CharField(
        'Telegram payment charge ID', max_length=255, unique=True, null=True, blank=True
    )
    provider_payment_charge_id = models.CharField(
        'Provider payment charge ID', max_length=255, blank=True
    )
    paid_at = models.DateTimeField('Дата оплаты', null=True, blank=True)
    error = models.TextField('Ошибка', blank=True)
    notification_sent_at = models.DateTimeField('Уведомление отправлено', null=True, blank=True)
    notification_error = models.TextField('Ошибка уведомления', blank=True)
    notification_chat_id = models.BigIntegerField(
        'ID чата уведомлений', null=True, blank=True, db_index=True
    )
    notification_message_id = models.PositiveBigIntegerField(
        'ID сообщения уведомления', null=True, blank=True
    )

    class Meta:
        verbose_name = 'Донат Stars'
        verbose_name_plural = 'Донаты Stars'
        ordering = ('-created_at',)

    def __str__(self):
        return f'{self.amount} Stars — {self.user}'


class TelegramBackup(models.Model):
    class Status(models.TextChoices):
        UPLOADING = 'uploading', 'Загружается'
        UPLOADED = 'uploaded', 'Загружен'
        FAILED = 'failed', 'Ошибка'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source_filename = models.CharField(max_length=255)
    size_bytes = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64)
    part_count = models.PositiveIntegerField(default=0)
    manifest_message_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    manifest_file_id = models.CharField(max_length=512, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.UPLOADING)
    error_message = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('-created_at',)

    def __str__(self):
        return f'{self.source_filename} · {self.created_at:%Y-%m-%d %H:%M:%S}'


class TelegramBackupPart(models.Model):
    backup = models.ForeignKey(
        TelegramBackup,
        on_delete=models.CASCADE,
        related_name='parts',
    )
    part_number = models.PositiveIntegerField()
    filename = models.CharField(max_length=255)
    size_bytes = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64)
    message_id = models.BigIntegerField(db_index=True)
    file_id = models.CharField(max_length=512)
    file_unique_id = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ('part_number',)
        constraints = [
            models.UniqueConstraint(
                fields=('backup', 'part_number'),
                name='unique_telegram_backup_part',
            )
        ]

    def __str__(self):
        return f'{self.backup_id} · часть {self.part_number}'


class RuntimeSetting(models.Model):
    class ValueType(models.TextChoices):
        STRING = 'string', 'Text'
        INTEGER = 'integer', 'Integer'
        BOOLEAN = 'boolean', 'Boolean'

    key = models.CharField('Ключ', max_length=100, unique=True)
    production_value = models.TextField('Production', blank=True, default='')
    development_value = models.TextField('Локальное значение', blank=True, default='')
    value_type = models.CharField(
        'Тип', max_length=16, choices=ValueType.choices, default=ValueType.STRING
    )
    is_secret = models.BooleanField('Секрет', default=False)
    description = models.CharField('Описание', max_length=255, blank=True)
    updated_at = models.DateTimeField('Изменено', auto_now=True)

    class Meta:
        ordering = ('key',)
        verbose_name = 'Настройка приложения'
        verbose_name_plural = 'Настройки приложения'

    def __str__(self):
        return self.key

    def value_for_environment(self, environment):
        if environment == 'DEV':
            return self.development_value
        return self.production_value

    def typed_value(self, environment):
        value = self.value_for_environment(environment)
        if self.value_type == self.ValueType.INTEGER:
            return int(value)
        if self.value_type == self.ValueType.BOOLEAN:
            return value.strip().lower() in {'1', 'true', 'yes', 'on'}
        return value
