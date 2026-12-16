"""Incremental user activity counters for low-cost health reporting."""

from datetime import timedelta

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from app.models import HealthUserActivity, HealthUserPopulationAggregate


ACTIVITY_WINDOW = timedelta(hours=24)
ACTIVITY_REFRESH_INTERVAL = timedelta(minutes=5)


@transaction.atomic
def record_user_activity(user, *, now=None):
    if user is None or not user.pk:
        return False

    now = now or timezone.now()
    activity, created = HealthUserActivity.objects.select_for_update().get_or_create(
        user_id=user.pk,
        defaults={'last_seen_at': now, 'active_24h': True},
    )
    became_active = created or not activity.active_24h
    if not created:
        refresh_activity = (
            became_active or activity.last_seen_at < now - ACTIVITY_REFRESH_INTERVAL
        )
        if refresh_activity:
            activity.active_24h = True
            activity.last_seen_at = max(activity.last_seen_at, now)
            activity.save(update_fields=('active_24h', 'last_seen_at'))

    if became_active:
        HealthUserPopulationAggregate.objects.filter(pk=1).update(
            users_active_24h=F('users_active_24h') + 1,
            updated_at=now,
        )
    return became_active


@transaction.atomic
def expire_inactive_user_activity(*, now=None):
    now = now or timezone.now()
    expired = HealthUserActivity.objects.filter(
        active_24h=True,
        last_seen_at__lt=now - ACTIVITY_WINDOW,
    ).update(active_24h=False)
    if expired:
        HealthUserPopulationAggregate.objects.filter(pk=1).update(
            users_active_24h=F('users_active_24h') - expired,
            updated_at=now,
        )
    return expired
