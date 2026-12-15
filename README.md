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
затем отдельные файлы `data/media`. JSON manifest хранит тип, путь, порядок,
размер, SHA-256 и Telegram `file_id` для каждого файла и части. Старые ZIP-бекапы
тоже поддерживаются при восстановлении.
Для восстановления нужен `file_id` manifest и явное подтверждение:

```bash
docker compose run --rm web python manage.py restoredb <manifest-file-id> --confirm
```

Manifest можно восстановить даже без локальных записей индекса. Ручное восстановление
тоже учитывает `ENVIRONMENT`: DEV получает только базу, PROD — базу и медиафайлы. Старые команды
`backup_tracker_database` и `restore_tracker_backup` сохранены как алиасы.

После восстановления базы или медиа на продакшене пересоберите все маленькие
превью обложек командой:

```bash
python manage.py rebuild_cover_previews
```

Команда не изменяет исходные изображения. Она также удаляет устаревшие превью
у раскрасок, у которых исходная обложка была удалена.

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
