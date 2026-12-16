import logging
import time
from io import StringIO
from pathlib import Path

from django.conf import settings
from django.core.management import BaseCommand, call_command

from app.health_telemetry import expire_inactive_user_activity

logger = logging.getLogger(__name__)
MONITOR_INTERVAL_SECONDS = 60
ACTIVITY_REFRESH_INTERVAL_SECONDS = 300
WORKLOAD_SAMPLE_INTERVAL_SECONDS = 600


class Command(BaseCommand):
    help = 'Refresh persisted health telemetry independently from Celery.'

    def handle(self, *args, **options):
        heartbeat = Path(settings.BASE_DIR) / 'data' / 'heartbeat_health_monitor'
        heartbeat.parent.mkdir(parents=True, exist_ok=True)
        last_activity_refresh = 0.0
        last_workload_sample = 0.0

        while True:
            loop_started = time.monotonic()
            try:
                now = time.monotonic()
                if now - last_activity_refresh >= ACTIVITY_REFRESH_INTERVAL_SECONDS:
                    last_activity_refresh = now
                    try:
                        expire_inactive_user_activity()
                    except Exception:
                        logger.exception('Could not refresh active-user counters')
                if now - last_workload_sample >= WORKLOAD_SAMPLE_INTERVAL_SECONDS:
                    last_workload_sample = now
                    try:
                        call_command('collecthealthtelemetry', stdout=StringIO())
                    except Exception:
                        logger.exception('Could not collect workload telemetry')
                heartbeat.touch()
            except Exception:
                logger.exception('Health monitor iteration failed')
            time.sleep(max(1, MONITOR_INTERVAL_SECONDS - (time.monotonic() - loop_started)))
