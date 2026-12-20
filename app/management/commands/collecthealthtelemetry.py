"""Persist periodic PostgreSQL and Redis workload snapshots."""

import logging
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import connection, transaction
from django.utils import timezone
from redis import Redis

from app.models import PostgresLoadSample, PostgresQuerySample, PostgresQueryStatState


logger = logging.getLogger(__name__)
RETENTION = timedelta(days=30)
DELETE_BATCH_SIZE = 5000
COUNTER_FIELDS = {
    'calls': int,
    'total_exec_time': float,
    'rows': int,
    'shared_blks_hit': int,
    'shared_blks_read': int,
    'temp_blks_read': int,
    'temp_blks_written': int,
    'wal_bytes': int,
}


def collect_query_samples(sampled_at):
    """Store deltas and fetch heavyweight SQL text only when counters changed."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT s.dbid, s.userid, s.queryid, s.toplevel,
                   d.datname, r.rolname,
                   s.calls, s.total_exec_time, s.rows,
                   s.shared_blks_hit, s.shared_blks_read,
                   s.temp_blks_read, s.temp_blks_written, s.wal_bytes
              FROM pg_stat_statements(false) AS s
              LEFT JOIN pg_database AS d ON d.oid = s.dbid
              LEFT JOIN pg_roles AS r ON r.oid = s.userid
             WHERE s.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
            """
        )
        rows = cursor.fetchall()
    if not rows:
        return 0

    database_oids = {row[0] for row in rows}
    previous = {
        (database_oid, user_oid, query_id, is_toplevel): (counters, query)
        for database_oid, user_oid, query_id, is_toplevel, counters, query in (
            PostgresQueryStatState.objects.filter(database_oid__in=database_oids).values_list(
                'database_oid', 'user_oid', 'query_id', 'is_toplevel', 'counters', 'query'
            )
        )
    }
    current_rows = []
    changed = []
    for row in rows:
        identity = (row[0], row[1], row[2], row[3])
        counters = {
            key: cast(value)
            for key, cast, value in zip(COUNTER_FIELDS, COUNTER_FIELDS.values(), row[6:])
        }
        old, _ = previous.get(identity, (None, ''))
        if old is None:
            changed.append(identity)
        current_rows.append((identity, row[4], row[5], counters, old))

    query_texts = {}
    if changed:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT s.dbid, s.userid, s.queryid, s.toplevel, s.query
                  FROM pg_stat_statements AS s
                  JOIN unnest(%s::oid[], %s::oid[], %s::bigint[], %s::boolean[])
                       AS wanted(dbid, userid, queryid, toplevel)
                    USING (dbid, userid, queryid, toplevel)
                """,
                [
                    [identity[0] for identity in changed],
                    [identity[1] for identity in changed],
                    [identity[2] for identity in changed],
                    [identity[3] for identity in changed],
                ],
            )
            query_texts = {(row[0], row[1], row[2], row[3]): row[4] for row in cursor.fetchall()}

    states, samples = [], []
    for identity, database_name, user_name, current, old in current_rows:
        database_oid, user_oid, query_id, is_toplevel = identity
        query = query_texts.get(identity, previous.get(identity, (None, ''))[1])
        if old is None or old != current:
            states.append(
                PostgresQueryStatState(
                    database_oid=database_oid,
                    user_oid=user_oid,
                    query_id=query_id,
                    is_toplevel=is_toplevel,
                    query=query,
                    counters=current,
                    observed_at=sampled_at,
                )
            )
        if old is None:
            continue
        delta = {key: current[key] - old.get(key, 0) for key in COUNTER_FIELDS}
        delta = {key: (current[key] if value < 0 else value) for key, value in delta.items()}
        if not any(delta.values()):
            continue
        samples.append(
            PostgresQuerySample(
                sampled_at=sampled_at,
                database_name=database_name or str(database_oid),
                user_name=user_name or str(user_oid),
                query_id=query_id,
                is_toplevel=is_toplevel,
                query=query,
                calls=delta['calls'],
                execution_time_ms=delta['total_exec_time'],
                rows=delta['rows'],
                shared_blks_hit=delta['shared_blks_hit'],
                shared_blks_read=delta['shared_blks_read'],
                temp_blks_read=delta['temp_blks_read'],
                temp_blks_written=delta['temp_blks_written'],
                wal_bytes=delta['wal_bytes'],
            )
        )

    with transaction.atomic():
        if states:
            PostgresQueryStatState.objects.bulk_create(
                states,
                batch_size=1000,
                update_conflicts=True,
                unique_fields=('database_oid', 'user_oid', 'query_id', 'is_toplevel'),
                update_fields=('counters', 'observed_at'),
            )
        if samples:
            PostgresQuerySample.objects.bulk_create(samples, batch_size=1000)
    return len(samples)


def collect_load_sample(sampled_at):
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT d.numbackends, d.xact_commit, d.xact_rollback,
                   d.blks_read, d.blks_hit, d.tup_returned, d.tup_fetched,
                   d.tup_inserted, d.tup_updated, d.tup_deleted,
                   d.temp_files, d.temp_bytes, d.deadlocks,
                   pg_database_size(current_database()),
                   (SELECT setting::integer FROM pg_settings WHERE name = 'max_connections'),
                   (SELECT count(*) FROM pg_stat_activity
                     WHERE datname = current_database() AND state = 'active'),
                   (SELECT count(*) FROM pg_stat_activity
                     WHERE datname = current_database() AND state = 'idle'),
                   (SELECT count(*) FROM pg_stat_activity
                     WHERE datname = current_database() AND state = 'active'
                       AND wait_event IS NOT NULL)
              FROM pg_stat_database AS d
             WHERE d.datname = current_database()
            """
        )
        row = cursor.fetchone()
    if row is None:
        raise RuntimeError('PostgreSQL database statistics are unavailable.')

    metrics = dict(
        zip(
            (
                'connections', 'transactions_committed', 'transactions_rolled_back',
                'blocks_read_from_disk', 'blocks_hit_in_cache', 'tuples_returned',
                'tuples_fetched', 'tuples_inserted', 'tuples_updated', 'tuples_deleted',
                'temp_files', 'temp_bytes', 'deadlocks', 'database_size_bytes',
                'max_connections', 'active_connections', 'idle_connections',
                'active_waiting_connections',
            ),
            row,
        )
    )
    blocks = metrics['blocks_hit_in_cache'] + metrics['blocks_read_from_disk']
    metrics['cache_hit_ratio'] = metrics['blocks_hit_in_cache'] / blocks if blocks else None

    redis_client = Redis.from_url(
        settings.CELERY_BROKER_URL,
        decode_responses=True,
        socket_connect_timeout=0.5,
        socket_timeout=0.5,
    )
    try:
        info = redis_client.info()
        metrics.update(
            {
                'redis_available': True,
                'redis_connected_clients': info.get('connected_clients'),
                'redis_blocked_clients': info.get('blocked_clients'),
                'redis_used_memory_bytes': info.get('used_memory'),
                'redis_ops_per_second': info.get('instantaneous_ops_per_sec'),
                'redis_keyspace_hits': info.get('keyspace_hits'),
                'redis_keyspace_misses': info.get('keyspace_misses'),
                'celery_default_queue': redis_client.llen('celery'),
            }
        )
    except Exception as error:
        metrics.update({'redis_available': False, 'redis_error_type': type(error).__name__})
        logger.warning('Could not collect Redis workload statistics: %s', type(error).__name__)
    finally:
        redis_client.close()

    PostgresLoadSample.objects.create(sampled_at=sampled_at, metrics=metrics)
    return metrics


def prune_old_samples(now=None):
    cutoff = (now or timezone.now()) - RETENTION
    deleted = 0
    for model, field in (
        (PostgresQuerySample, 'sampled_at'),
        (PostgresLoadSample, 'sampled_at'),
    ):
        old_ids = list(
            model.objects.filter(**{f'{field}__lt': cutoff})
            .order_by('pk')
            .values_list('pk', flat=True)[:DELETE_BATCH_SIZE]
        )
        if old_ids:
            result = model.objects.filter(pk__in=old_ids).delete()
            deleted += result[0]
    return deleted


class Command(BaseCommand):
    help = 'Persists a lightweight PostgreSQL and Redis workload sample.'

    def handle(self, *args, **options):
        sampled_at = timezone.now()
        query_count = collect_query_samples(sampled_at)
        metrics = collect_load_sample(sampled_at)
        deleted = prune_old_samples(sampled_at)
        self.stdout.write(
            f'{sampled_at.isoformat()}: {query_count} query deltas, '
            f'{metrics["connections"]} DB connections, {deleted} old rows pruned.'
        )
