"""Public Redis-only signal endpoint for the scheduled database backup."""

import logging

import redis
from celery import current_app
from django.conf import settings
from django.http import JsonResponse


logger = logging.getLogger(__name__)
BACKUP_STATE_KEY = 'coloring-tracker:backup-endpoint:v1'
BACKUP_COOLDOWN_SECONDS = 23 * 60 * 60 + 55 * 60

# Preserve the duration when upgrading the old hash with a key-level TTL.
_STATE_SCRIPT = """
local now = tonumber(redis.call('TIME')[1])
local ttl = redis.call('TTL', KEYS[1])
if ttl >= 0 then
    if not redis.call('HGET', KEYS[1], 'next_allowed_at') then
        redis.call('HSET', KEYS[1], 'next_allowed_at', now + ttl)
    end
    redis.call('PERSIST', KEYS[1])
end
"""

_RESERVE_COOLDOWN_SCRIPT = _STATE_SCRIPT + """
local next_allowed = tonumber(redis.call('HGET', KEYS[1], 'next_allowed_at')) or 0
local reserved = 0
if now >= next_allowed then
    redis.call('HSET', KEYS[1], 'next_allowed_at', now + tonumber(ARGV[1]))
    reserved = 1
end
return {reserved, redis.call('HGET', KEYS[1], 'duration_seconds') or false}
"""


def record_backup_duration(duration_seconds):
    """Update the cached duration without extending the cooldown."""
    client = redis.Redis.from_url(settings.REDIS_CACHE_URL)
    try:
        client.eval(
            _STATE_SCRIPT + "redis.call('HSET', KEYS[1], 'duration_seconds', ARGV[1]); return 1",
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
        created, raw_duration = client.eval(
            _RESERVE_COOLDOWN_SCRIPT,
            1,
            BACKUP_STATE_KEY,
            BACKUP_COOLDOWN_SECONDS,
        )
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
