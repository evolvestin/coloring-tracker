# Coloring Tracker

Мобильный трекер раскрасок на Django и Vue 3. Django хранит каталог и данные,
Vue отвечает за WebApp-интерфейс.

## Локальная разработка в контейнерах

1. Скопируйте `.env.example` в `.env` и задайте инфраструктурные параметры.
2. Укажите `ENVIRONMENT=DEV` в `.env` и запустите сервисы профилем окружения:
   `docker compose --profile DEV up --build`. На production задайте
   `ENVIRONMENT=PROD`; обычный `docker compose up -d` запускает основные
   сервисы без Vite frontend.
3. Создайте первого администратора командой
   `docker compose exec web python manage.py createsuperuser`, затем добавьте
   необходимые строки Runtime settings вручную в Django admin.

Для просмотра интерфейса в браузере откройте `http://localhost:8023/<telegram_id>/`.
Это локальный iframe-предпросмотр с сохранёнными размерами WebApp и без
публикации локального сервера в интернет.

Compose запускает PostgreSQL, Redis, Django, Vite, Celery и Telegram-бота.

## Telegram-бекап PostgreSQL

Бекап хранится в приватном Telegram-канале отдельным backup-ботом. Интеграция
отключена по умолчанию, пока канал не создан. После создания канала добавьте
бота администратором с правами отправки, удаления и редактирования документов.
ID канала задаётся только в `coloring_tracker/backup_constants.py`.
В Runtime settings включите `TELEGRAM_BACKUP_ENABLED` и задайте
`TELEGRAM_BOT_TOKEN`; в `.env` укажите `TELEGRAM_API_ID` и `TELEGRAM_API_HASH`.
Затем проверьте доступ:

```bash
docker compose run --rm web python manage.py telegram_backup_healthcheck
docker compose run --rm worker python manage.py backupdb
```

Каждый бекап публикуется как части ZIP-архива с PostgreSQL custom dump (`db.dump`)
и файлами `data/media`, а также JSON manifest.
Для восстановления нужен `file_id` manifest и явное подтверждение:

```bash
docker compose run --rm web python manage.py restoredb <manifest-file-id> --confirm
```

Manifest можно восстановить даже без локальных записей индекса; восстановление возвращает
и базу, и медиафайлы. Старые команды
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
`ENVIRONMENT=DEV` или `VITE_DEV_MODE=true` экран автоматически использует
безопасный тестовый сценарий: Stars не списываются, а оплату можно подтвердить
кнопкой «Проверить без списания».
Порты Django и Vite доступны только с `localhost`; reverse proxy,
туннелирование и связанные с ними сервисы отсутствуют.

## Структура

- `coloring_tracker/` — конфигурация Django;
- `app/` — доменная модель, admin и JSON API;
- `frontend_webapp/` — Vue-интерфейс;
- `tracker_bot/` — бот, открывающий опубликованный WebApp;
