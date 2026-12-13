"""Public, cached operational and data-integrity report for the tracker."""

import shutil
import time
from datetime import datetime, timedelta, timezone as datetime_timezone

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
    LogEntry,
    MarkerPalette,
    RandomizerRun,
    StarDonation,
    TrackerUser,
    UserBook,
)


HEALTH_CACHE_KEY = 'tracker_health_report_v1'
HEALTH_LOCK_KEY = f'{HEALTH_CACHE_KEY}:refresh_lock'
HEALTH_CACHE_TTL_SECONDS = 20 * 60
HEALTH_CACHE_RETENTION_SECONDS = 24 * 60 * 60
HEALTH_REFRESH_LOCK_SECONDS = 10 * 60
HEALTH_REFRESH_WAIT_SECONDS = 0.25
DATA_CHECK_TIMEOUT_MS = 700
BEAT_STALE_SECONDS = 10 * 60
LOW_STORAGE_PERCENT = 5


def _check_database():
    started_at = time.perf_counter()
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
            cursor.fetchone()
        status = 'ok'
    except Exception:
        status = 'error'
    return {'status': status, 'response_ms': round((time.perf_counter() - started_at) * 1000)}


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
        status = 'ok'
    except Exception:
        status = 'error'
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
    return {'status': status, 'response_ms': round((time.perf_counter() - started_at) * 1000)}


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
    checks['storage'] = _check_storage()

    if checks['database']['status'] != 'ok' or checks['redis']['status'] != 'ok':
        data_metrics = {'status': 'warning', 'error': 'Data metrics unavailable.'}
    else:
        try:
            data_metrics = _collect_data_metrics()
            log_window = LogEntry.objects.filter(created_at__gte=now - timedelta(hours=24))
            data_metrics['activity_24h'] = log_window.aggregate(
                requests=Count('id'),
                server_errors=Count('id', filter=Q(status_code__gte=500)),
            )
            if data_metrics['activity_24h']['server_errors']:
                data_metrics['status'] = 'warning'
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
