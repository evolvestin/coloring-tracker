import os
import secrets
import sys
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

from coloring_tracker import backup_constants

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / '.env')
ENVIRONMENT = os.getenv('ENVIRONMENT', 'DEV').strip().upper()
if ENVIRONMENT not in {'DEV', 'PROD'}:
    raise ImproperlyConfigured('ENVIRONMENT must be DEV or PROD')
DEBUG = ENVIRONMENT == 'DEV'
ALLOWED_HOSTS = ['*']

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': 'coloring',
        'USER': 'user',
        'PASSWORD': os.getenv('POSTGRES_PASSWORD', 'postgres'),
        'HOST': os.getenv('POSTGRES_HOST', 'localhost'),
        'PORT': os.getenv('POSTGRES_PORT', '5432'),
    }
}
DATABASES['bootstrap'] = {
    **DATABASES['default'],
    'NAME': 'postgres',
}


def _load_django_secret_key():
    database = DATABASES['default']
    try:
        import psycopg

        with psycopg.connect(
            dbname=database['NAME'],
            user=database['USER'],
            password=database['PASSWORD'],
            host=database['HOST'],
            port=database['PORT'],
            connect_timeout=3,
        ) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    'SELECT production_value, development_value '
                    'FROM app_runtimesetting WHERE key = %s',
                    ('DJANGO_SECRET_KEY',),
                )
                row = cursor.fetchone()
    except Exception as error:
        row = None
        lookup_error = error
    else:
        lookup_error = None

    if row:
        value = row[1] if ENVIRONMENT == 'DEV' else row[0]
        if value:
            return value

    # Migrations and the empty-database restore run before the RuntimeSetting
    # row exists. They get an ephemeral key; serving processes require the DB row.
    is_setup_command = (
        Path(sys.argv[0]).name == 'manage.py'
        and len(sys.argv) > 1
        and sys.argv[1] in {
            'migrate',
            'restoredb',
            'import_telegram_api_credentials_from_env',
            'export_telegram_api_credentials',
        }
    )
    if is_setup_command:
        return secrets.token_urlsafe(64)
    if lookup_error is not None:
        raise ImproperlyConfigured(
            'Cannot read DJANGO_SECRET_KEY from RuntimeSetting; the database must be available.'
        ) from lookup_error
    raise ImproperlyConfigured(
        'DJANGO_SECRET_KEY is missing from RuntimeSetting for the active environment.'
    )


SECRET_KEY = _load_django_secret_key()


def _load_runtime_setting_value(key):
    database = DATABASES['default']
    try:
        import psycopg

        with psycopg.connect(
            dbname=database['NAME'],
            user=database['USER'],
            password=database['PASSWORD'],
            host=database['HOST'],
            port=database['PORT'],
            connect_timeout=3,
        ) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    'SELECT production_value, development_value '
                    'FROM app_runtimesetting WHERE key = %s',
                    (key,),
                )
                row = cursor.fetchone()
    except Exception:
        return ''
    if row is None:
        return ''
    return row[1] if ENVIRONMENT == 'DEV' else row[0]


SENTRY_DSN = _load_runtime_setting_value('SENTRY_DSN').strip()
SENTRY_TRACES_SAMPLE_RATE = _load_runtime_setting_value('SENTRY_TRACES_SAMPLE_RATE').strip()
if SENTRY_DSN:
    import sentry_sdk

    sentry_sdk.init(
        dsn=SENTRY_DSN,
        traces_sample_rate=float(SENTRY_TRACES_SAMPLE_RATE or '0.05'),
        send_default_pii=False,
    )


csrf_origins_env = _load_runtime_setting_value('DJANGO_CSRF_TRUSTED_ORIGINS')
CSRF_TRUSTED_ORIGINS = [origin.strip() for origin in csrf_origins_env.split(',') if origin.strip()]
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

TIME_ZONE = 'Europe/Minsk'
LANGUAGE_CODE = 'ru'
USE_TZ = True
USE_I18N = True

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django_vite',
    'app.apps.AppConfig',
]
MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'app.middleware.UserActivityLogMiddleware',
]
ROOT_URLCONF = 'coloring_tracker.urls'
TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ]
        },
    }
]
WSGI_APPLICATION = 'coloring_tracker.wsgi.application'
ASGI_APPLICATION = 'coloring_tracker.asgi.application'
CELERY_BROKER_URL = os.getenv('CELERY_BROKER_URL', 'redis://localhost:6379/0')
REDIS_CACHE_URL = os.getenv('REDIS_CACHE_URL', CELERY_BROKER_URL)
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.redis.RedisCache',
        'LOCATION': REDIS_CACHE_URL,
        'OPTIONS': {
            'socket_connect_timeout': 0.5,
            'socket_timeout': 0.5,
        },
    },
}
# Tasks are fire-and-forget: neither the bot nor the web application reads their
# return values.  Keeping a Redis result backend made publishing a notification
# depend on a second, unnecessary Redis connection in the bot process.
CELERY_RESULT_BACKEND = None
CELERY_TASK_IGNORE_RESULT = True
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
CELERY_BROKER_CONNECTION_RETRY = True
CELERY_TASK_PUBLISH_RETRY = True
CELERY_BEAT_SCHEDULE = {
    'daily-telegram-postgresql-backup': {
        'task': 'app.tasks.backup_tracker_database',
        'schedule': 86400.0,
    },
    'retry-pending-donation-notifications': {
        'task': 'app.tasks.retry_pending_donation_notifications',
        'schedule': 300.0,
    },
    'retry-missing-image-variants': {
        'task': 'app.tasks.schedule_missing_image_variants',
        'schedule': 900.0,
    },
}

TELEGRAM_BACKUP_CHAT_ID = backup_constants.TELEGRAM_BACKUP_CHAT_ID
TELEGRAM_BACKUP_API_BASE_URL = backup_constants.TELEGRAM_BACKUP_API_BASE_URL
TELEGRAM_BACKUP_LOCAL_FILE_MODE = backup_constants.TELEGRAM_BACKUP_LOCAL_FILE_MODE
TELEGRAM_BACKUP_PART_SIZE_BYTES = backup_constants.TELEGRAM_BACKUP_PART_SIZE_BYTES
TELEGRAM_BACKUP_SHARED_DIR = backup_constants.TELEGRAM_BACKUP_SHARED_DIR

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'data' / 'staticfiles'
STATICFILES_DIRS = [BASE_DIR / 'frontend_webapp' / 'dist']
STORAGES = {
    # Django 5 requires the default storage to be retained whenever STORAGES
    # is customised. ColoringWork.photo uses this filesystem backend.
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage'},
}
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'data' / 'media'
DERIVED_MEDIA_ROOT = BASE_DIR / 'data' / 'derived-media'
DERIVED_MEDIA_URL = '/derived-media/'
DJANGO_VITE = {
    'default': {
        'dev_mode': DEBUG,
        'manifest_path': str(BASE_DIR / 'frontend_webapp' / 'dist' / 'manifest.json'),
        'dev_server_host': 'localhost',
        'dev_server_port': 5173,
    }
}
