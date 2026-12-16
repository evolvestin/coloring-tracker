"""Persist minimal WebApp activity without request payloads or identifiers."""

import logging
import time

logger = logging.getLogger(__name__)


class UserActivityLogMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        started_at = time.perf_counter()
        response = self.get_response(request)
        self._record(request, response, started_at)
        return response

    @staticmethod
    def _record(request, response, started_at):
        path = request.path_info
        if path == '/':
            event_type = 'webapp_open'
            action = '/'
        elif path == '/api/tracker/events/' and getattr(request, 'activity_action', None):
            event_type = 'page_view'
            action = request.activity_action
        elif path.startswith('/api/tracker/'):
            event_type = 'api_request'
            match = getattr(request, 'resolver_match', None)
            action = getattr(match, 'route', '') or 'unmatched_api_route'
        else:
            return

        try:
            from app.models import LogEntry

            user = getattr(request, 'tracker_user', None)
            LogEntry.objects.create(
                user=user,
                event_type=event_type,
                action=action[:255],
                method=request.method[:10],
                status_code=response.status_code,
                duration_ms=max(0, round((time.perf_counter() - started_at) * 1000)),
            )
            if user and path.startswith('/api/tracker/'):
                from app.health_telemetry import record_user_activity

                record_user_activity(user)
        except Exception:
            # Activity logging must not turn a successful user request into an error.
            logger.exception('Could not persist WebApp activity log entry.')
