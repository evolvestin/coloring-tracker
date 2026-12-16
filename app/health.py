"""Public, cached operational and data-integrity report for the tracker."""

import os
import shutil
import time
from datetime import datetime, timedelta, timezone as datetime_timezone

import requests
from coloring_tracker.celery import celery_app
from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import Count, Q
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET
from redis import Redis

from app.models import (
    ColoringBook,
    ColoringColorCode,
    ColoringPage,
    ColoringPagePhoto,
    ColoringSuggestion,
    ColoringWork,
    HealthUserPopulationAggregate,
    LogEntry,
    MarkerPalette,
    PostgresLoadSample,
    PostgresQuerySample,
    RandomizerRun,
    StarDonation,
    TrackerUser,
    UserBook,
)


HEALTH_CACHE_KEY = 'tracker_health_report_v4'
HEALTH_LOCK_KEY = f'{HEALTH_CACHE_KEY}:refresh_lock'
HEALTH_CACHE_TTL_SECONDS = 20 * 60
HEALTH_CACHE_RETENTION_SECONDS = 24 * 60 * 60
HEALTH_REFRESH_LOCK_SECONDS = 10 * 60
HEALTH_REFRESH_WAIT_SECONDS = 6
DATA_CHECK_TIMEOUT_MS = 700
BEAT_STALE_SECONDS = 10 * 60
BOT_HEARTBEAT_STALE_SECONDS = 2 * 60
BOT_POLL_ERROR_STALE_SECONDS = 2 * 60
TELEMETRY_STALE_SECONDS = 30 * 60
LOW_STORAGE_PERCENT = 5


def _check_database():
    started_at = time.perf_counter()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT pg_database_size(current_database()),
                       (SELECT setting::integer FROM pg_settings WHERE name = 'max_connections'),
                       (SELECT count(*) FROM pg_stat_activity
                         WHERE datname = current_database() AND state = 'active'),
                       (SELECT count(*) FROM pg_stat_activity
                         WHERE datname = current_database() AND state = 'idle'),
                       (SELECT count(*) FROM pg_stat_activity
                         WHERE datname = current_database() AND state = 'active'
                           AND wait_event IS NOT NULL)
                """
            )
            db_size, max_connections, active, idle, waiting = cursor.fetchone()
        status = 'ok'
        details = {
            'database_size_bytes': db_size,
            'max_connections': max_connections,
            'active_connections': active,
            'idle_connections': idle,
            'active_waiting_connections': waiting,
        }
    except Exception as error:
        status = 'error'
        details = {'error_type': type(error).__name__}
    return {
        **details,
        'status': status,
        'response_ms': round((time.perf_counter() - started_at) * 1000),
    }


def _check_redis():
    started_at = time.perf_counter()
    client = None
    try:
        client = Redis.from_url(
            settings.CELERY_BROKER_URL,
            socket_connect_timeout=0.5,
            socket_timeout=0.5,
        )
        client.ping()
        info = client.info()
        status = 'ok'
        details = {
            'connected_clients': info.get('connected_clients'),
            'blocked_clients': info.get('blocked_clients'),
            'used_memory_bytes': info.get('used_memory'),
            'ops_per_second': info.get('instantaneous_ops_per_sec'),
            'keyspace_hits': info.get('keyspace_hits'),
            'keyspace_misses': info.get('keyspace_misses'),
            'celery_queue_depth': client.llen('celery'),
        }
    except Exception as error:
        status = 'error'
        details = {'error_type': type(error).__name__}
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
    return {
        **details,
        'status': status,
        'response_ms': round((time.perf_counter() - started_at) * 1000),
    }


def _check_celery_workers(redis_available):
    started_at = time.perf_counter()
    if not redis_available:
        return {'status': 'error', 'workers': [], 'response_ms': 0}
    try:
        workers = celery_app.control.inspect(timeout=0.3).ping() or {}
        status = 'ok' if workers else 'error'
        details = {'workers': sorted(workers)}
    except Exception:
        status = 'error'
        details = {'workers': []}
    details.update(
        {'status': status, 'response_ms': round((time.perf_counter() - started_at) * 1000)}
    )
    return details


def _check_celery_beat(now):
    schedule_path = settings.BASE_DIR / 'data' / 'celerybeat-schedule'
    try:
        modified_at = datetime.fromtimestamp(
            schedule_path.stat().st_mtime, tz=datetime_timezone.utc
        )
        age_seconds = max(0, round((now - modified_at).total_seconds()))
        return {
            'status': 'ok' if age_seconds <= BEAT_STALE_SECONDS else 'warning',
            'last_action_at': modified_at.isoformat(),
            'age_seconds': age_seconds,
        }
    except OSError:
        return {'status': 'warning', 'last_action_at': None, 'age_seconds': None}


def _check_storage():
    try:
        usage = shutil.disk_usage(settings.MEDIA_ROOT)
        free_percent = round((usage.free / usage.total) * 100, 1) if usage.total else 0
        return {
            'status': 'warning' if free_percent < LOW_STORAGE_PERCENT else 'ok',
            'free_bytes': usage.free,
            'free_percent': free_percent,
        }
    except OSError:
        return {'status': 'error'}


def _check_webapp_assets():
    if settings.DEBUG:
        entrypoint = settings.BASE_DIR / 'frontend_webapp' / 'src' / 'main.js'
    else:
        entrypoint = settings.BASE_DIR / 'frontend_webapp' / 'dist' / 'manifest.json'
    available = entrypoint.is_file()
    return {
        'status': 'ok' if available else 'error',
        'mode': 'vite_dev' if settings.DEBUG else 'vite_manifest',
        'entrypoint_available': available,
    }


def _check_bot_heartbeat(now):
    heartbeat_path = settings.BASE_DIR / 'data' / 'heartbeat_bot'
    error_path = settings.BASE_DIR / 'data' / 'heartbeat_bot_poll_error'
    try:
        modified_at = datetime.fromtimestamp(
            heartbeat_path.stat().st_mtime,
            tz=datetime_timezone.utc,
        )
        age_seconds = max(0, round((now - modified_at).total_seconds()))
        status = 'ok' if age_seconds <= BOT_HEARTBEAT_STALE_SECONDS else 'warning'
        details = {
            'last_action_at': modified_at.isoformat(),
            'age_seconds': age_seconds,
        }
        try:
            error_at = datetime.fromtimestamp(
                error_path.stat().st_mtime,
                tz=datetime_timezone.utc,
            )
            error_age = max(0, round((now - error_at).total_seconds()))
            details['last_poll_error_at'] = error_at.isoformat()
            details['poll_error_age_seconds'] = error_age
            if error_age <= BOT_POLL_ERROR_STALE_SECONDS:
                status = 'error'
        except OSError:
            details['last_poll_error_at'] = None
        return {'status': status, **details}
    except OSError:
        return {'status': 'warning', 'last_action_at': None, 'age_seconds': None}


def _check_health_monitor(now):
    marker = settings.BASE_DIR / 'data' / 'heartbeat_health_monitor'
    try:
        age_seconds = max(0, round(now.timestamp() - marker.stat().st_mtime))
    except OSError:
        return {'status': 'error', 'detail': 'Health monitor heartbeat is missing.'}
    return {'status': 'error' if age_seconds > 180 else 'ok', 'age_seconds': age_seconds}


def _check_telegram_bot_api():
    """Check the private backup Bot API without exposing its separate token."""
    started_at = time.perf_counter()
    try:
        token = os.getenv('TELEGRAM_BACKUP_TOKEN', '').strip()
        if not token:
            return {'status': 'warning', 'configured': False, 'response_ms': 0}
        response = requests.post(
            f'{settings.TELEGRAM_BACKUP_API_BASE_URL}/bot{token}/getMe',
            timeout=(0.5, 1.0),
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get('ok') is not True:
            raise RuntimeError('Telegram Bot API returned an unsuccessful response.')
        status = 'ok'
    except Exception as error:
        status = 'error'
        error_type = type(error).__name__
    return {
        'status': status,
        'response_ms': round((time.perf_counter() - started_at) * 1000),
        **({'error_type': error_type} if status == 'error' else {}),
    }


def _collect_data_metrics():
    """Return exact counters and integrity findings under a strict SQL timeout."""
    started_at = time.perf_counter()
    models = (
        ('users', TrackerUser),
        ('books', ColoringBook),
        ('pages', ColoringPage),
        ('user_books', UserBook),
        ('completed_works', ColoringWork),
        ('photos', ColoringPagePhoto),
        ('color_codes', ColoringColorCode),
        ('suggestions', ColoringSuggestion),
        ('donations', StarDonation),
        ('randomizer_runs', RandomizerRun),
        ('marker_palettes', MarkerPalette),
    )
    quote = connection.ops.quote_name
    counts = ',\n'.join(
        f'(SELECT COUNT(*) FROM {quote(model._meta.db_table)}) AS {name}'
        for name, model in models
    )
    pages = quote(ColoringPage._meta.db_table)
    user_books = quote(UserBook._meta.db_table)
    books = quote(ColoringBook._meta.db_table)
    works = quote(ColoringWork._meta.db_table)
    sql = f'''
        WITH page_ranges AS MATERIALIZED (
            SELECT book_id, number, spread_end,
                   LAG(COALESCE(spread_end, number)) OVER (
                       PARTITION BY book_id ORDER BY number
                   ) AS previous_end
            FROM {pages}
        )
        SELECT {counts},
            (SELECT COUNT(*) FROM page_ranges
             WHERE spread_end IS NOT NULL AND spread_end <= number) AS invalid_spreads,
            (SELECT COUNT(*) FROM page_ranges
             WHERE previous_end IS NOT NULL AND number <= previous_end) AS overlapping_pages,
            (SELECT COUNT(*) FROM {works} AS cw
             JOIN {user_books} AS ub ON ub.id = cw.user_book_id
             JOIN {pages} AS cp ON cp.id = cw.page_id
             WHERE ub.book_id <> cp.book_id) AS mismatched_works,
            (SELECT COUNT(*) FROM {user_books} AS ub
             JOIN {books} AS book ON book.id = ub.book_id
             WHERE (book.owner_id IS NOT NULL AND book.owner_id <> ub.user_id)
                OR (book.owner_id IS NULL AND book.is_published = FALSE)
            ) AS invalid_collections,
            (SELECT created_at FROM {works} ORDER BY created_at DESC LIMIT 1)
                AS last_work_created_at
    '''
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(f"SET LOCAL statement_timeout = '{DATA_CHECK_TIMEOUT_MS}ms'")
            cursor.execute(sql)
            row = cursor.fetchone()

    names = [name for name, _ in models] + [
        'invalid_spreads',
        'overlapping_pages',
        'mismatched_works',
        'invalid_collections',
        'last_work_created_at',
    ]
    values = dict(zip(names, row))
    last_work = values.pop('last_work_created_at')
    integrity = {
        name: values.pop(name)
        for name in (
            'invalid_spreads',
            'overlapping_pages',
            'mismatched_works',
            'invalid_collections',
        )
    }
    return {
        'status': 'warning' if any(integrity.values()) else 'ok',
        'response_ms': round((time.perf_counter() - started_at) * 1000),
        'counts': values,
        'integrity': integrity,
        'last_work_created_at': last_work.isoformat() if last_work else None,
    }


def _collect_health_report():
    started_at = time.perf_counter()
    now = timezone.now()
    checks = {
        'database': _check_database(),
        'redis': _check_redis(),
    }
    checks['celery_workers'] = _check_celery_workers(checks['redis']['status'] == 'ok')
    checks['celery_beat'] = _check_celery_beat(now)
    checks['telegram_bot'] = _check_bot_heartbeat(now)
    checks['health_monitor'] = _check_health_monitor(now)
    checks['telegram_bot_api'] = _check_telegram_bot_api()
    checks['webapp_assets'] = _check_webapp_assets()
    checks['storage'] = _check_storage()

    if checks['database']['status'] != 'ok' or checks['redis']['status'] != 'ok':
        data_metrics = {'status': 'warning', 'error': 'Data metrics unavailable.'}
    else:
        try:
            data_metrics = _collect_data_metrics()
            log_window = LogEntry.objects.filter(created_at__gte=now - timedelta(hours=24))
            data_metrics['activity_24h'] = log_window.aggregate(
                requests=Count('id', filter=Q(event_type=LogEntry.EVENT_API_REQUEST)),
                page_views=Count('id', filter=Q(event_type=LogEntry.EVENT_PAGE_VIEW)),
                webapp_opens=Count('id', filter=Q(event_type=LogEntry.EVENT_WEBAPP_OPEN)),
                telegram_actions=Count(
                    'id', filter=Q(event_type=LogEntry.EVENT_TELEGRAM_ACTION)
                ),
                server_errors=Count('id', filter=Q(status_code__gte=500)),
            )
            from app.health_telemetry import expire_inactive_user_activity

            expire_inactive_user_activity(now=now)
            population = HealthUserPopulationAggregate.objects.filter(pk=1).values(
                'users_total',
                'telegram_users_total',
                'guest_users_total',
                'users_active_24h',
                'updated_at',
            ).first()
            data_metrics['user_counts'] = population or {'status': 'initializing'}
            if population:
                data_metrics['user_counts']['updated_at'] = population['updated_at'].isoformat()

            latest_load = PostgresLoadSample.objects.order_by('-sampled_at').values(
                'sampled_at', 'metrics'
            ).first()
            if latest_load:
                load_age = max(0, round((now - latest_load['sampled_at']).total_seconds()))
                data_metrics['workload_telemetry'] = {
                    'status': 'warning' if load_age > TELEMETRY_STALE_SECONDS else 'ok',
                    'sampled_at': latest_load['sampled_at'].isoformat(),
                    'age_seconds': load_age,
                    'metrics': latest_load['metrics'],
                }
                last_query_sample = PostgresQuerySample.objects.order_by('-sampled_at').values_list(
                    'sampled_at', flat=True
                ).first()
                data_metrics['workload_telemetry']['last_query_sample_at'] = (
                    last_query_sample.isoformat() if last_query_sample else None
                )
                if load_age > TELEMETRY_STALE_SECONDS:
                    data_metrics['status'] = 'warning'
            else:
                data_metrics['workload_telemetry'] = {'status': 'initializing'}
            if data_metrics['activity_24h']['server_errors']:
                data_metrics['status'] = 'warning'
            data_metrics['last_actions'] = {
                'user_action_at': (
                    LogEntry.objects.order_by('-created_at')
                    .values_list('created_at', flat=True)
                    .first()
                ),
                'completed_work_at': (
                    ColoringWork.objects.order_by('-created_at')
                    .values_list('created_at', flat=True)
                    .first()
                ),
                'suggestion_at': (
                    ColoringSuggestion.objects.order_by('-created_at')
                    .values_list('created_at', flat=True)
                    .first()
                ),
                'donation_at': (
                    StarDonation.objects.order_by('-created_at')
                    .values_list('created_at', flat=True)
                    .first()
                ),
            }
            data_metrics['last_actions'] = {
                name: value.isoformat() if value else None
                for name, value in data_metrics['last_actions'].items()
            }
        except Exception:
            data_metrics = {'status': 'warning', 'error': 'Data metrics unavailable.'}

    critical = any(check['status'] == 'error' for check in checks.values())
    warning = data_metrics['status'] == 'warning' or any(
        check['status'] == 'warning' for check in checks.values()
    )
    return {
        'status': 'critical' if critical else 'warning' if warning else 'ok',
        'checked_at': now.isoformat(),
        'duration_ms': round((time.perf_counter() - started_at) * 1000),
        'checks': checks,
        'data': data_metrics,
    }


def _report_age(report, now):
    cached_at = datetime.fromisoformat(report['cached_at'])
    if timezone.is_naive(cached_at):
        cached_at = timezone.make_aware(cached_at, timezone.get_current_timezone())
    return max(0, round((now - cached_at).total_seconds()))


def _response(report, *, stale=False, cache_available=True):
    now = timezone.now()
    age_seconds = _report_age(report, now)
    payload = {key: value for key, value in report.items() if key != 'cached_at'}
    payload.update(
        {
            'last_request_at': report['cached_at'],
            'seconds_since_last_request': age_seconds,
            'cache': {
                'ttl_seconds': HEALTH_CACHE_TTL_SECONDS,
                'age_seconds': age_seconds,
                'refresh_in_seconds': max(0, HEALTH_CACHE_TTL_SECONDS - age_seconds),
                'stale': stale or age_seconds >= HEALTH_CACHE_TTL_SECONDS,
                'shared': cache_available,
            },
        }
    )
    status = report.get('status', 'critical')
    return JsonResponse(
        payload,
        status=503 if status == 'critical' else 200,
        json_dumps_params={'ensure_ascii': False},
        content_type='application/json; charset=utf-8',
        headers={
            'Cache-Control': 'no-store',
            'X-Robots-Tag': 'noindex, nofollow, noarchive',
        },
    )


def _uncached_response():
    report = _collect_health_report()
    report['cached_at'] = timezone.now().isoformat()
    return _response(report, cache_available=False)


@require_GET
def liveness(request):
    """Minimal process check for Docker; full diagnostics use /health/."""
    return JsonResponse(
        {'status': 'ok'},
        headers={'Cache-Control': 'no-store', 'X-Robots-Tag': 'noindex, nofollow, noarchive'},
    )


@require_GET
def health(request):
    """Return one shared health report, refreshed at most every 20 minutes."""
    now = timezone.now()
    try:
        report = cache.get(HEALTH_CACHE_KEY)
    except Exception:
        return _uncached_response()

    if report is not None and _report_age(report, now) < HEALTH_CACHE_TTL_SECONDS:
        return _response(report)

    try:
        owns_lock = cache.add(
            HEALTH_LOCK_KEY,
            True,
            timeout=HEALTH_REFRESH_LOCK_SECONDS,
        )
    except Exception:
        return _uncached_response()

    if owns_lock:
        try:
            report = _collect_health_report()
            report['cached_at'] = timezone.now().isoformat()
            cache.set(
                HEALTH_CACHE_KEY,
                report,
                timeout=HEALTH_CACHE_RETENTION_SECONDS,
            )
            return _response(report)
        except Exception:
            if report is None:
                try:
                    report = cache.get(HEALTH_CACHE_KEY)
                except Exception:
                    report = None
            if report is not None:
                return _response(report, stale=True)
            return JsonResponse(
                {'status': 'critical', 'detail': 'Health report is temporarily unavailable.'},
                status=503,
            )
        finally:
            try:
                cache.delete(HEALTH_LOCK_KEY)
            except Exception:
                pass

    deadline = time.monotonic() + HEALTH_REFRESH_WAIT_SECONDS
    while time.monotonic() < deadline:
        time.sleep(0.05)
        try:
            report = cache.get(HEALTH_CACHE_KEY)
        except Exception:
            break
        if report is not None:
            age_seconds = _report_age(report, timezone.now())
            if age_seconds < HEALTH_CACHE_TTL_SECONDS:
                return _response(report)

    try:
        report = cache.get(HEALTH_CACHE_KEY)
    except Exception:
        report = None
    if report is not None:
        return _response(report, stale=True)
    return JsonResponse(
        {'status': 'critical', 'detail': 'Health report refresh is already in progress.'},
        status=503,
    )
