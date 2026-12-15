# Coloring Tracker

Мобильный трекер раскрасок на Django и Vue 3. Django хранит каталог и данные,
Vue отвечает за WebApp-интерфейс.

## Локальная разработка в контейнерах

1. Скопируйте `.env.example` в `.env` и задайте инфраструктурные параметры.
   Секретный `TELEGRAM_BOT_TOKEN` приложения хранится в Runtime settings отдельно
   для DEV и PROD. `TELEGRAM_BACKUP_TOKEN` в `.env` — токен production backup-бота,
   которым локальная среда получает production backup.
2. Укажите `ENVIRONMENT=DEV` в `.env` и запустите сервисы профилем окружения:
   `docker compose --profile DEV up --build`. На production задайте
   `ENVIRONMENT=PROD`; обычный `docker compose up -d` запускает основные
   сервисы без Vite frontend.
3. При пустой базе Compose автоматически загрузит резервную копию из file_id,
   записанного в описании команды `/backup`. В DEV загрузится только база; в
   PROD — база и изображения. Для существующей базы автоматическое восстановление
   пропускается.

Для просмотра интерфейса в браузере откройте `http://localhost:8023/<telegram_id>/`.
Это локальный iframe-предпросмотр с сохранёнными размерами WebApp и без
публикации локального сервера в интернет.

Compose запускает PostgreSQL, Redis, Django, Vite, Celery и Telegram-бота.

## Telegram-бекап PostgreSQL

Бекап хранится в приватном Telegram-канале отдельным backup-ботом. Интеграция
отключена по умолчанию, пока канал не создан. После создания канала добавьте
бота администратором с правами отправки, удаления и редактирования документов.
ID канала задаётся только в `coloring_tracker/backup_constants.py`.
В Runtime settings включите `TELEGRAM_BACKUP_ENABLED` и задайте application
`TELEGRAM_BOT_TOKEN` отдельно для DEV и PROD. `TELEGRAM_BACKUP_TOKEN` в `.env`
используется только Telegram backup API: для чтения `/backup`, загрузки backup и
восстановления production backup в локальную среду. `TELEGRAM_API_ID` и
`TELEGRAM_API_HASH` хранятся как секретные Runtime settings; bootstrap-копия
находится в настройках роли PostgreSQL, чтобы Bot API запускался до восстановления
app-базы.
Затем проверьте доступ:

```bash
docker compose run --rm web python manage.py telegram_backup_healthcheck
docker compose run --rm worker python manage.py backupdb
```

Каждый бекап публикуется отдельными файлами: сначала части PostgreSQL custom dump,
затем только оригиналы обложек, фото работ и цветовых кодов. JSON manifest хранит тип, путь, порядок,
размер, SHA-256 и Telegram `file_id` для каждого файла и части. Старые ZIP-бекапы
тоже поддерживаются при восстановлении.
Для восстановления нужен `file_id` manifest и явное подтверждение:

```bash
docker compose run --rm web python manage.py restoredb <manifest-file-id> --confirm
```

Manifest можно восстановить даже без локальных записей индекса. Ручное восстановление
тоже учитывает `ENVIRONMENT`: DEV получает только базу, PROD — базу и медиафайлы. Старые команды
`backup_tracker_database` и `restore_tracker_backup` сохранены как алиасы.

Производные изображения хранятся отдельно в `data/derived-media`, не попадают в
бекап и повторно строятся из оригиналов в фоне. После восстановления можно
поставить генерацию отсутствующих размеров в очередь:

```bash
python manage.py rebuild_image_variants
```

Small — фиксированный холст 360×480, medium — 720×960, оба WebP; large всегда
отдаёт оригинальный файл без изменения. Каталог и сетки используют small,
личная обложка в коллекции — medium, просмотр изображения — large. Бэкфилл
обрабатывает один источник за шаг с паузой 2 секунды; интервал можно увеличить
активным переопределением `IMAGE_VARIANT_BACKFILL_INTERVAL_SECONDS` типа Integer
в RuntimeSetting отдельно для DEV/PROD. Code default — 2 секунды. Для двух
размеров обложки изображение декодируется один раз.

PostgreSQL загружает `pg_stat_statements` при старте. Миграция создаёт расширение,
а Postgres сохраняет статистику между перезапусками (`pg_stat_statements.save`).
Для просмотра тяжёлых запросов:

```sql
SELECT calls, round(total_exec_time::numeric, 1) AS total_ms,
       round(mean_exec_time::numeric, 1) AS mean_ms, rows, left(query, 240) AS query
FROM pg_stat_statements
ORDER BY total_exec_time DESC
LIMIT 30;
```

Sentry включается секретным RuntimeSetting `SENTRY_DSN`; без DSN отправки
телеметрии нет. `SENTRY_TRACES_SAMPLE_RATE` задаёт долю трассировок через
RuntimeSetting (code default — 0.05).

Для поддержки проекта через Telegram Stars включите `TELEGRAM_STARS_ENABLED=true`.
Быстрые варианты суммы хранятся в константе `DONATION_PRESETS`, а пользователь
может указать любую целую сумму. В локальной разработке при
`ENVIRONMENT=DEV` экран автоматически использует
безопасный тестовый сценарий: Stars не списываются, а оплату можно подтвердить
кнопкой «Проверить без списания».
Порты Django и Vite доступны только с `localhost`; reverse proxy,
туннелирование и связанные с ними сервисы отсутствуют.

## Структура

- `coloring_tracker/` — конфигурация Django;
- `app/` — доменная модель, admin и JSON API;
- `frontend_webapp/` — Vue-интерфейс;
- `tracker_bot/` — бот, открывающий опубликованный WebApp;
