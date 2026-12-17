"""Public Redis-only signal endpoint for the scheduled database backup."""

import logging

import redis
from celery import current_app
from django.conf import settings
from django.http import JsonResponse


logger = logging.getLogger(__name__)
BACKUP_STATE_KEY = 'coloring-tracker:backup-endpoint:v1'
BACKUP_COOLDOWN_SECONDS = 23 * 60 * 60 + 55 * 60

# Reserve the cooldown and create the hash atomically. The hash stores the
# marker and the last duration; subsequent HSET updates preserve its expiry.
_RESERVE_COOLDOWN_SCRIPT = """
if redis.call('EXISTS', KEYS[1]) == 0 then
    redis.call('HSET', KEYS[1], 'cooldown_started', '1')
    redis.call('EXPIRE', KEYS[1], ARGV[1])
    return 1
end
return 0
"""


def record_backup_duration(duration_seconds):
    """Update the cached duration without creating or extending a cooldown."""
    client = redis.Redis.from_url(settings.REDIS_CACHE_URL)
    try:
        # Do not recreate the key if its cooldown expired while the task ran.
        client.eval(
            "if redis.call('EXISTS', KEYS[1]) == 1 then "
            "redis.call('HSET', KEYS[1], 'duration_seconds', ARGV[1]); "
            "return 1 else return 0 end",
            1,
            BACKUP_STATE_KEY,
            str(duration_seconds),
        )
    finally:
        client.close()


def backup_signal(request):
    """Return the last duration from Redis and signal a backup at most daily."""
    duration = None
    client = None
    try:
        client = redis.Redis.from_url(settings.REDIS_CACHE_URL)
        created = client.eval(
            _RESERVE_COOLDOWN_SCRIPT,
            1,
            BACKUP_STATE_KEY,
            BACKUP_COOLDOWN_SECONDS,
        )
        raw_duration = client.hget(BACKUP_STATE_KEY, 'duration_seconds')
        if raw_duration is not None:
            duration = float(raw_duration)
        if created:
            try:
                current_app.send_task('app.tasks.backup_tracker_database')
            except Exception:
                # Keep the reservation: enqueue delivery can be ambiguous, and
                # releasing it could allow concurrent duplicate backups.
                logger.exception('Could not enqueue backup task from public signal')
    except Exception:
        # The endpoint remains a best-effort public signal and never consults DB.
        logger.exception('Backup signal could not access Redis')
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    return JsonResponse(
        {'duration_seconds': duration},
        status=200,
        headers={
            'Cache-Control': 'no-store',
            'X-Robots-Tag': 'noindex, nofollow, noarchive',
        },
    )
