import json

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db.models import Case, Count, IntegerField, Prefetch, Value, When
from django.http import JsonResponse
from django.forms.utils import flatatt
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html, mark_safe

from app.models import (
    ColoringBook,
    ColoringColorCode,
    ColoringPage,
    ColoringPagePhoto,
    ColoringSuggestion,
    ColoringWork,
    LogEntry,
    Marker,
    MarkerPalette,
    MarkerPaletteItem,
    MarkerSet,
    PostgresLoadSample,
    PostgresQuerySample,
    ReferencePagePalette,
    RandomizerRun,
    RuntimeSetting,
    StarDonation,
    TelegramBackup,
    TelegramBackupPart,
    TrackerUser,
    UserBook,
)
from app.image_uploads import clone_image_upload
from app.page_import import ColoringBookPagesImportForm, sync_book_pages


def icon_count_label(count):
    number = abs(count) % 100
    last_digit = number % 10
    if 11 <= number <= 19 or last_digit == 0 or last_digit >= 5:
        word = 'раз'
    elif last_digit == 1:
        word = 'раз'
    else:
        word = 'раза'
    return f'{count} {word}'


class FlowerIconSelect(forms.Select):
    class Media:
        css = {'all': ('app/admin/flower-icon-picker.css',)}
        js = ('app/admin/flower-icon-picker.js',)

    def render(self, name, value, attrs=None, renderer=None):
        final_attrs = self.build_attrs(self.attrs, attrs)
        input_id = final_attrs.get('id', name)
        current_value = '' if value is None else str(value)
        icon_counts = self.attrs.get('data-icon-counts', {})
        options = []

        for option_value, option_label in self.choices:
            option_value = '' if option_value is None else str(option_value)
            selected = option_value == current_value
            count = int(icon_counts.get(option_value, 0)) if option_value else 0
            is_unused = bool(option_value and count == 0)
            state = 'свободен' if is_unused else f'используется {icon_count_label(count)}'
            classes = 'flower-icon-option'
            if selected:
                classes += ' is-selected'
            if is_unused:
                classes += ' is-unused'
            label = 'Без значка' if not option_value else option_label
            aria_label = label if not option_value else f'{label} — {state}'
            count_label = '' if not option_value else icon_count_label(count)
            options.append(
                format_html(
                    '<button type="button" class="{}" data-value="{}" '
                    'aria-label="{}" aria-pressed="{}" title="{}">'
                    '<span class="flower-icon-glyph">{}</span><small>{}</small></button>',
                    classes,
                    option_value,
                    aria_label,
                    'true' if selected else 'false',
                    aria_label,
                    label,
                    f'выбран · {count_label}' if selected else count_label,
                )
            )

        hidden_attrs = {
            'type': 'hidden',
            'name': name,
            'id': input_id,
            'value': current_value,
        }
        hidden = format_html('<input{}>', flatatt(hidden_attrs))
        return format_html(
            '<div class="flower-icon-picker" data-flower-icon-picker>{}<div '
            'class="flower-icon-options">{}</div><p class="flower-icon-help">'
            'Зелёные варианты ещё не выбраны ни у одной раскраски.</p></div>',
            hidden,
            mark_safe(''.join(str(option) for option in options)),
        )


class ColoringBookAdminForm(forms.ModelForm):
    class Meta:
        model = ColoringBook
        fields = (
            'title',
            'owner',
            'author',
            'publisher',
            'cover',
            'description',
            'is_published',
            'report_icon',
        )
        widgets = {'report_icon': FlowerIconSelect}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        icon_counts = dict(
            ColoringBook.objects.filter(owner__isnull=True)
            .exclude(report_icon='')
            .values('report_icon')
            .annotate(total=Count('pk'))
            .values_list('report_icon', 'total')
        )
        self.fields['report_icon'].widget.attrs['data-icon-counts'] = icon_counts
        self.fields['cover'].label = 'Обложка'
        self.fields['cover'].help_text = 'Загрузите исходное изображение. Размеры для интерфейса создаются в фоне.'


class ColoringPageFormSet(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        pages = []
        for form in self.forms:
            if not form.is_valid():
                continue
            if self._should_delete_form(form):
                continue
            if not form.cleaned_data or form.cleaned_data.get('DELETE'):
                continue
            number = form.cleaned_data.get('number')
            if number is None:
                continue
            spread_end = form.cleaned_data.get('spread_end')
            last_page = spread_end or number
            pages.append((number, last_page, form))

        pages.sort(key=lambda item: item[0])
        for i in range(len(pages) - 1):
            num1, last1, form1 = pages[i]
            num2, last2, form2 = pages[i + 1]
            if num1 <= last2 and num2 <= last1:
                msg = 'Страницы и развороты в одной раскраске не должны пересекаться.'
                form1.add_error('number', msg)
                form2.add_error('number', msg)


class ColoringPageInline(admin.TabularInline):
    model = ColoringPage
    formset = ColoringPageFormSet
    extra = 1
    fields = ('number', 'spread_end', 'title')
    template = 'admin/app/coloringpage/tabular.html'


class ColoringBookOriginFilter(admin.SimpleListFilter):
    title = 'Источник раскраски'
    parameter_name = 'origin'

    def lookups(self, request, model_admin):
        return (
            ('admin', 'Добавлена администратором'),
            ('user', 'Добавлена пользователем'),
        )

    def queryset(self, request, queryset):
        if self.value() == 'admin':
            return queryset.filter(owner__isnull=True)
        if self.value() == 'user':
            return queryset.filter(owner__isnull=False)
        return queryset


def pluralize_ru(count, one, two, many):
    n = abs(count) % 100
    n1 = n % 10
    if 11 <= n <= 19:
        return f'{count} {many}'
    if 2 <= n1 <= 4:
        return f'{count} {two}'
    if n1 == 1:
        return f'{count} {one}'
    return f'{count} {many}'


@admin.register(ColoringBook)
class ColoringBookAdmin(admin.ModelAdmin):
    form = ColoringBookAdminForm
    change_form_template = 'admin/app/coloringbook/change_form.html'
    list_display = (
        'source_badge',
        'title',
        'owner',
        'report_icon',
        'author',
        'publisher',
        'is_published',
        'page_count',
    )
    list_filter = (ColoringBookOriginFilter, 'is_published')
    search_fields = ('title', 'author', 'publisher', 'owner__display_name', 'owner__username')
    inlines = (ColoringPageInline,)

    class Media:
        css = {'all': ('app/admin/tracker-admin.css',)}

    def get_queryset(self, request):
        queryset = (
            super()
            .get_queryset(request)
            .annotate(
                _source_order=Case(
                    When(owner__isnull=True, then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                )
            )
            .prefetch_related('pages')
        )
        if not request.GET.get('o'):
            queryset = queryset.order_by('_source_order', 'title', 'pk')
        return queryset

    def get_ordering(self, request):
        # `_source_order` is added in get_queryset(), so it cannot be passed
        # to ModelAdmin.get_queryset() before the annotation exists.
        return super().get_ordering(request) if request.GET.get('o') else ()

    def save_model(self, request, obj, form, change):
        if 'cover' in form.changed_data and obj.cover:
            obj.cover_original = clone_image_upload(obj.cover)
        super().save_model(request, obj, form, change)

    @admin.display(description='Источник')
    def source_badge(self, book):
        if book.owner_id:
            return format_html(
                '<span class="tracker-source-badge tracker-source-badge--user">ПОЛЬЗОВАТЕЛЬ</span>'
            )
        return format_html(
            '<span class="tracker-source-badge tracker-source-badge--admin">АДМИНИСТРАТОР</span>'
        )

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                '<path:object_id>/pages-json/',
                self.admin_site.admin_view(self.pages_json_view),
                name='app_coloringbook_pages_json',
            ),
        ]
        return custom_urls + urls

    def change_view(self, request, object_id, form_url='', extra_context=None):
        extra_context = extra_context or {}
        extra_context['pages_json_url'] = reverse(
            'admin:app_coloringbook_pages_json', args=(object_id,)
        )
        return super().change_view(request, object_id, form_url, extra_context)

    def pages_json_view(self, request, object_id):
        book = get_object_or_404(ColoringBook, pk=object_id)
        if not self.has_change_permission(request, book):
            raise PermissionDenied

        initial = {
            (
                f'{page.number}-{page.spread_end}' if page.spread_end else str(page.number)
            ): page.title
            for page in book.pages.all().order_by('number')
        }
        form = ColoringBookPagesImportForm(
            request.POST if request.method == 'POST' else None,
            initial={'pages_json': json.dumps(initial, ensure_ascii=False, indent=2)},
        )
        if request.method == 'POST' and form.is_valid():
            result = sync_book_pages(book, form.cleaned_data['pages_json'])
            self.message_user(
                request,
                'Страницы синхронизированы: '
                f'создано {result["created"]}, изменено {result["updated"]}, '
                f'удалено {result["deleted"]}.',
                messages.SUCCESS,
            )
            return redirect('admin:app_coloringbook_change', object_id=book.pk)

        context = {
            **self.admin_site.each_context(request),
            'title': 'Импорт страниц из JSON',
            'book': book,
            'form': form,
            'change_url': reverse('admin:app_coloringbook_change', args=(book.pk,)),
            'opts': self.model._meta,
        }
        return TemplateResponse(request, 'admin/app/coloringbook/pages_json.html', context)

    @admin.display(description='Страниц')
    def page_count(self, book):
        total = book.total_pages_count
        spreads = book.spreads_count
        if spreads:
            return f'{total} ({pluralize_ru(spreads, "разворот", "разворота", "разворотов")})'
        return str(total)


@admin.register(UserBook)
class UserBookAdmin(admin.ModelAdmin):
    list_display = ('book', 'user', 'created_at')
    search_fields = ('book__title', 'user__username')


@admin.register(ColoringWork)
class ColoringWorkAdmin(admin.ModelAdmin):
    list_display = ('user_book', 'page', 'completed_at', 'hide_in_report')
    list_filter = ('completed_at', 'user_book__book', 'hide_in_report')
    fields = ('user_book', 'page', 'completed_at', 'note', 'hide_in_report')


@admin.register(RandomizerRun)
class RandomizerRunAdmin(admin.ModelAdmin):
    list_display = ('user', 'scope', 'page', 'created_at')
    list_filter = ('created_at',)
    search_fields = ('user__display_name', 'user__username', 'page__book__title')
    readonly_fields = ('user', 'user_book', 'page', 'created_at', 'updated_at')

    @admin.display(description='Область')
    def scope(self, run):
        return run.user_book.book.title if run.user_book_id else 'Вся коллекция'


@admin.register(ColoringPagePhoto)
class ColoringPagePhotoAdmin(admin.ModelAdmin):
    list_display = ('user_book', 'page', 'created_at')
    list_filter = ('user_book__book',)
    fields = ('user_book', 'page', 'image')


@admin.register(ColoringColorCode)
class ColoringColorCodeAdmin(admin.ModelAdmin):
    list_display = ('user_book', 'page', 'created_at')
    list_filter = ('user_book__book',)
    fields = ('user_book', 'page', 'image')


@admin.register(Marker)
class MarkerAdmin(admin.ModelAdmin):
    list_display = ('marker_type', 'manufacturer', 'series', 'symbol', 'number', 'hex_color', 'created_by', 'is_hidden', 'created_at')
    search_fields = ('manufacturer', 'series', 'symbol', 'number', 'shade_name', 'hex_color', 'created_by__username', 'created_by__display_name', 'created_by__telegram_id')
    list_filter = ('is_hidden', 'created_by', 'marker_type', 'manufacturer', 'created_at')
    list_editable = ('is_hidden',)
    readonly_fields = ('created_by', 'created_at', 'updated_at')

    @admin.action(description='Скрыть выбранные маркеры из поиска')
    def hide_markers(self, request, queryset):
        self.message_user(request, f'Скрыто маркеров: {queryset.update(is_hidden=True)}.')

    @admin.action(description='Вернуть выбранные маркеры в поиск')
    def show_markers(self, request, queryset):
        self.message_user(request, f'Возвращено маркеров: {queryset.update(is_hidden=False)}.')

    actions = ('hide_markers', 'show_markers')


@admin.register(MarkerSet)
class MarkerSetAdmin(admin.ModelAdmin):
    list_display = ('manufacturer', 'marker_type', 'name', 'shade_count')
    list_filter = ('manufacturer', 'marker_type')
    search_fields = ('manufacturer', 'name')
    readonly_fields = ('created_at', 'updated_at')

    @admin.display(description='Оттенков')
    def shade_count(self, marker_set):
        return marker_set.markers.count()


@admin.register(ReferencePagePalette)
class ReferencePagePaletteAdmin(admin.ModelAdmin):
    list_display = ('book', 'page_number', 'variant_name', 'status', 'source_label', 'updated_at')
    list_filter = ('status', 'source_label')
    search_fields = ('book__title', 'page_number', 'variant_name')
    readonly_fields = ('created_at', 'updated_at')


@admin.register(MarkerPalette)
class MarkerPaletteAdmin(admin.ModelAdmin):
    list_display = ('user_book', 'page', 'item_count', 'allow_import', 'created_at')
    list_filter = ('allow_import', 'created_at')
    search_fields = ('user_book__user__username', 'user_book__book__title', 'page__number')
    readonly_fields = ('fingerprint', 'created_at', 'updated_at')

    @admin.display(description='Маркеров')
    def item_count(self, palette):
        return palette.items.count()


@admin.register(MarkerPaletteItem)
class MarkerPaletteItemAdmin(admin.ModelAdmin):
    list_display = ('palette', 'marker', 'usage_level', 'position')
    list_filter = ('usage_level',)
    search_fields = (
        'marker__manufacturer',
        'marker__marker_type',
        'marker__symbol',
        'marker__number',
        'palette__user_book__book__title',
    )


@admin.register(ColoringSuggestion)
class ColoringSuggestionAdmin(admin.ModelAdmin):
    list_display = (
        'title',
        'user_link',
        'created_at',
        'notification_status',
        'reply_status',
    )
    list_filter = ('notification_sent_at', 'reply_sent_at', 'created_at')
    search_fields = ('title', 'source_text', 'user__display_name', 'user__username')
    readonly_fields = (
        'user_link',
        'fingerprint',
        'notification_sent_at',
        'notification_error',
        'reply_sent_at',
        'reply_error',
        'created_at',
        'updated_at',
    )
    fieldsets = (
        (
            'Предложение',
            {'fields': ('user_link', 'title', 'source_text', 'created_at', 'updated_at')},
        ),
        (
            'Техническая проверка',
            {'fields': ('fingerprint', 'notification_sent_at', 'notification_error')},
        ),
        (
            'Ответ пользователю',
            {
                'fields': (
                    'moderation_chat_id',
                    'moderation_message_id',
                    'reply_sent_at',
                    'reply_error',
                ),
                'description': (
                    'Ответ отправляется из группы модераторов: найдите это сообщение и сделайте '
                    'на него reply. Бот скопирует ответ пользователю вместе с форматированием, '
                    'медиа и другими поддерживаемыми типами сообщений.'
                ),
            },
        ),
    )

    @admin.display(description='Пользователь')
    def user_link(self, suggestion):
        url = reverse('admin:app_trackeruser_change', args=(suggestion.user_id,))
        return format_html('<a href="{}">{}</a>', url, suggestion.user)

    @admin.display(description='Уведомление')
    def notification_status(self, suggestion):
        if suggestion.notification_sent_at:
            return 'Отправлено'
        return (
            'Ошибка: ' + suggestion.notification_error[:80]
            if suggestion.notification_error
            else 'В очереди'
        )

    @admin.display(description='Ответ')
    def reply_status(self, suggestion):
        if suggestion.reply_sent_at:
            return 'Отправлен'
        return (
            'Ошибка: ' + suggestion.reply_error[:80] if suggestion.reply_error else 'Не отправлен'
        )


@admin.register(StarDonation)
class StarDonationAdmin(admin.ModelAdmin):
    list_display = (
        'user',
        'amount',
        'status',
        'is_test',
        'paid_at',
        'notification_status',
        'created_at',
    )
    list_filter = ('status', 'is_test', 'notification_sent_at', 'created_at')
    search_fields = ('user__display_name', 'user__username', 'user__telegram_id', 'payload')
    readonly_fields = (
        'user',
        'amount',
        'payload',
        'status',
        'is_test',
        'invoice_url',
        'telegram_payment_charge_id',
        'provider_payment_charge_id',
        'paid_at',
        'error',
        'notification_sent_at',
        'notification_error',
        'notification_chat_id',
        'notification_message_id',
        'created_at',
        'updated_at',
    )

    def has_add_permission(self, request):
        return False

    @admin.display(description='Уведомление')
    def notification_status(self, donation):
        if donation.is_test:
            return 'Тест — не отправляется'
        if donation.notification_sent_at:
            return 'Отправлено'
        return (
            'Ошибка: ' + donation.notification_error[:80]
            if donation.notification_error
            else 'В очереди'
        )


class TelegramBackupPartInline(admin.TabularInline):
    model = TelegramBackupPart
    extra = 0
    readonly_fields = (
        'part_number',
        'filename',
        'size_bytes',
        'sha256',
        'message_id',
        'file_id',
        'file_unique_id',
    )


@admin.register(TelegramBackup)
class TelegramBackupAdmin(admin.ModelAdmin):
    list_display = (
        'created_at',
        'source_filename',
        'size_bytes',
        'part_count',
        'status',
        'manifest_file_id',
    )
    list_filter = ('status', 'created_at')
    search_fields = ('source_filename', 'manifest_file_id', 'sha256')
    readonly_fields = (
        'id',
        'source_filename',
        'size_bytes',
        'sha256',
        'part_count',
        'manifest_message_id',
        'manifest_file_id',
        'status',
        'error_message',
        'created_at',
        'updated_at',
    )
    inlines = (TelegramBackupPartInline,)


@admin.register(LogEntry)
class LogEntryAdmin(admin.ModelAdmin):
    list_display = (
        'created_at',
        'user',
        'event_type',
        'method',
        'action',
        'status_code',
        'duration_ms',
    )
    list_filter = ('event_type', 'method', 'status_code', 'created_at')
    search_fields = ('action', 'user__telegram_id', 'user__username')
    readonly_fields = (
        'user',
        'event_type',
        'action',
        'method',
        'status_code',
        'duration_ms',
        'created_at',
    )
    date_hierarchy = 'created_at'
    ordering = ('-created_at',)
    list_per_page = 50

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PostgresLoadSample)
class PostgresLoadSampleAdmin(admin.ModelAdmin):
    list_display = ('sampled_at',)
    readonly_fields = ('sampled_at', 'metrics')
    ordering = ('-sampled_at',)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PostgresQuerySample)
class PostgresQuerySampleAdmin(admin.ModelAdmin):
    list_display = ('sampled_at', 'database_name', 'query_id', 'calls', 'execution_time_ms')
    readonly_fields = (
        'sampled_at',
        'database_name',
        'user_name',
        'query_id',
        'is_toplevel',
        'query',
        'calls',
        'execution_time_ms',
        'rows',
        'shared_blks_hit',
        'shared_blks_read',
        'temp_blks_read',
        'temp_blks_written',
        'wal_bytes',
    )
    search_fields = ('query', 'query_id')
    ordering = ('-sampled_at',)
    list_per_page = 50

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class RuntimeSettingVisibilityFilter(admin.SimpleListFilter):
    title = 'видимость значения'
    parameter_name = 'is_secret'

    def lookups(self, request, model_admin):
        return (('1', 'Секретные'), ('0', 'Обычные'))

    def queryset(self, request, queryset):
        if self.value() == '1':
            return queryset.filter(is_secret=True)
        if self.value() == '0':
            return queryset.filter(is_secret=False)
        return queryset


@admin.register(RuntimeSetting)
class RuntimeSettingAdmin(admin.ModelAdmin):
    change_list_template = 'admin/runtime_setting_change_list.html'
    list_display = ('key', 'value_type', 'is_secret', 'updated_at')
    list_filter = ('value_type', RuntimeSettingVisibilityFilter)
    search_fields = ('key', 'description')
    ordering = ('key',)
    list_per_page = 200
    readonly_fields = ('updated_at',)

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        from app.telegram_api_credentials import (
            TELEGRAM_API_SETTING_KEYS,
            sync_runtime_telegram_api_credentials_to_postgres_role,
        )

        if obj.key in TELEGRAM_API_SETTING_KEYS:
            sync_runtime_telegram_api_credentials_to_postgres_role()

    fieldsets = (
        (
            'Настройка',
            {
                'fields': (
                    'key',
                    'production_value',
                    'development_value',
                    'value_type',
                    'is_secret',
                )
            },
        ),
        ('Описание', {'fields': ('description', 'updated_at')}),
    )

    def get_urls(self):
        custom_urls = [
            path(
                'reveal/<int:object_id>/',
                self.admin_site.admin_view(self.reveal_value),
                name='app_runtimesetting_reveal',
            )
        ]
        return custom_urls + super().get_urls()

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context=extra_context)
        context = getattr(response, 'context_data', None)
        if context is None:
            return response

        changelist = context.get('cl')
        groups = []
        if changelist is not None:
            for setting in changelist.queryset.order_by('key'):
                production_value = setting.value_for_environment('PROD')
                development_value = setting.value_for_environment('DEV')
                groups.append(
                    {
                        'key': setting.key,
                        'description': setting.description,
                        'value_type': setting.get_value_type_display(),
                        'is_secret': setting.is_secret,
                        'edit_url': reverse(
                            'admin:app_runtimesetting_change', args=(setting.pk,)
                        ),
                        'values_match': production_value == development_value,
                        'production': {
                            'value': '' if setting.is_secret else production_value,
                            'is_secret': setting.is_secret,
                            'has_value': bool(production_value),
                            'reveal_url': reverse(
                                'admin:app_runtimesetting_reveal', args=(setting.pk,)
                            )
                            + '?environment=PROD',
                        },
                        'development': {
                            'value': '' if setting.is_secret else development_value,
                            'is_secret': setting.is_secret,
                            'has_value': bool(development_value),
                            'reveal_url': reverse(
                                'admin:app_runtimesetting_reveal', args=(setting.pk,)
                            )
                            + '?environment=DEV',
                        },
                    }
                )

        context['runtime_setting_groups'] = groups
        return response

    def reveal_value(self, request, object_id):
        if request.method != 'GET':
            return JsonResponse({'error': 'Method not allowed'}, status=405)
        if not request.user.is_superuser:
            return JsonResponse({'error': 'Permission denied'}, status=403)

        setting = get_object_or_404(RuntimeSetting, pk=object_id)
        if not setting.is_secret:
            return JsonResponse({'error': 'This setting is not secret'}, status=400)
        environment = request.GET.get('environment', 'PROD')
        if environment not in {'DEV', 'PROD'}:
            return JsonResponse({'error': 'Invalid environment'}, status=400)
        response = JsonResponse({'value': setting.value_for_environment(environment)})
        response['Cache-Control'] = 'private, no-store'
        return response

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


@admin.register(TrackerUser)
class TrackerUserAdmin(admin.ModelAdmin):
    list_display = (
        'display_name',
        'username',
        'telegram_id',
        'created_marker_count',
        'marker_creation_blocked',
        'stats_books',
        'stats_completed',
        'stats_total',
        'stats_progress',
        'tracker_preview_link',
        'webapp_viewport',
        'created_at',
    )
    search_fields = ('display_name', 'username', 'telegram_id')
    list_filter = ('marker_creation_blocked', 'created_at')
    readonly_fields = ('tracker_preview_link', 'statistics')

    @admin.action(description='Запретить пользователям создавать новые маркеры')
    def block_marker_creation(self, request, queryset):
        self.message_user(request, f'Ограничено пользователей: {queryset.update(marker_creation_blocked=True)}.')

    @admin.action(description='Разрешить пользователям создавать новые маркеры')
    def allow_marker_creation(self, request, queryset):
        self.message_user(request, f'Разрешено пользователей: {queryset.update(marker_creation_blocked=False)}.')

    actions = ('block_marker_creation', 'allow_marker_creation')

    class Media:
        css = {'all': ('app/admin/tracker-admin.css',)}

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(_created_marker_count=Count('created_markers', distinct=True))
            .prefetch_related(
                Prefetch(
                    'books',
                    queryset=UserBook.objects.select_related('book').prefetch_related(
                        'book__pages', 'works'
                    ),
                )
            )
        )

    @admin.display(description='Создал маркеров', ordering='_created_marker_count')
    def created_marker_count(self, user):
        count = user._created_marker_count
        url = reverse('admin:app_marker_changelist') + f'?created_by__id__exact={user.pk}'
        return format_html('<a href="{}">{}</a>', url, count)

    @staticmethod
    def _statistics(user):
        if not hasattr(user, '_tracker_admin_statistics'):
            books = list(user.books.all())
            total = sum(book.book.total_works_count for book in books)
            completed = sum(book.works.count() for book in books)
            user._tracker_admin_statistics = {
                'books': len(books),
                'completed': completed,
                'total': total,
                'progress': round(completed * 100 / total) if total else 0,
            }
        return user._tracker_admin_statistics

    @admin.display(description='Раскрасок')
    def stats_books(self, user):
        return self._statistics(user)['books']

    @admin.display(description='Раскрашено')
    def stats_completed(self, user):
        return self._statistics(user)['completed']

    @admin.display(description='Работ всего')
    def stats_total(self, user):
        return self._statistics(user)['total']

    @admin.display(description='Прогресс')
    def stats_progress(self, user):
        return f'{self._statistics(user)["progress"]}%'

    @admin.display(description='Статистика пользователя')
    def statistics(self, user):
        stats = self._statistics(user)
        books_label = pluralize_ru(stats['books'], 'раскраска', 'раскраски', 'раскрасок')
        return format_html(
            '<div class="tracker-user-statistics">'
            '<div><b>{}</b><span>раскрашено</span></div>'
            '<div><b>{}</b><span>{}</span></div>'
            '<div><b>{}</b><span>работ всего</span></div>'
            '<div><b>{}%</b><span>прогресс</span></div>'
            '</div>',
            stats['completed'],
            stats['books'],
            books_label.split(' ', 1)[1],
            stats['total'],
            stats['progress'],
        )

    @admin.display(description='Предпросмотр')
    def tracker_preview_link(self, user):
        if not user.telegram_id:
            return '—'
        url = reverse('tracker-preview', args=(user.telegram_id,))
        return format_html('<a href="{}" target="_blank" rel="noopener">Открыть iframe</a>', url)

    @admin.display(description='Размер WebApp')
    def webapp_viewport(self, user):
        if not user.webapp_viewport_width or not user.webapp_viewport_height:
            return '—'
        return f'{user.webapp_viewport_width} × {user.webapp_viewport_height}'
