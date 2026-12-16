from django.db import transaction
from django.db.models import F
from django.db.models.signals import post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver
from django.utils import timezone

from app.image_variants import VARIANT_SIZES, VARIANT_STORAGE, source_field_for, variant_name
from app.models import (
    ColoringBook,
    ColoringColorCode,
    ColoringPagePhoto,
    HealthUserActivity,
    HealthUserPopulationAggregate,
    TrackerUser,
)


IMAGE_MODELS = (ColoringBook, ColoringPagePhoto, ColoringColorCode)


@receiver(post_save, sender=TrackerUser)
def count_tracker_user_creation(sender, instance, created, **kwargs):
    if not created:
        return
    changes = {'users_total': F('users_total') + 1, 'updated_at': timezone.now()}
    if instance.telegram_id is not None:
        changes['telegram_users_total'] = F('telegram_users_total') + 1
    if instance.session_key:
        changes['guest_users_total'] = F('guest_users_total') + 1
    HealthUserPopulationAggregate.objects.filter(pk=1).update(**changes)


@receiver(pre_delete, sender=TrackerUser)
def count_tracker_user_deletion(sender, instance, **kwargs):
    changes = {'users_total': F('users_total') - 1, 'updated_at': timezone.now()}
    if instance.telegram_id is not None:
        changes['telegram_users_total'] = F('telegram_users_total') - 1
    if instance.session_key:
        changes['guest_users_total'] = F('guest_users_total') - 1
    if HealthUserActivity.objects.filter(user_id=instance.pk, active_24h=True).exists():
        changes['users_active_24h'] = F('users_active_24h') - 1
    HealthUserPopulationAggregate.objects.filter(pk=1).update(**changes)


@receiver(pre_save)
def remember_image_source_change(sender, instance, **kwargs):
    if sender not in IMAGE_MODELS:
        return
    old = sender.objects.filter(pk=instance.pk).first() if instance.pk else None
    old_source = source_field_for(old) if old else None
    instance._old_image_source_name = old_source.name if old_source else ''


@receiver(post_save)
def queue_image_variants(sender, instance, **kwargs):
    if sender not in IMAGE_MODELS:
        return
    source = source_field_for(instance)
    old_name = getattr(instance, '_old_image_source_name', '')
    source_name = source.name if source else ''
    if old_name and old_name != source_name:
        for size in VARIANT_SIZES:
            VARIANT_STORAGE.delete(variant_name(old_name, size))
    if not source:
        return
    sizes = ('small', 'medium') if sender is ColoringBook else ('small',)
    model_label, object_id, source_name = sender._meta.label, instance.pk, source.name

    def enqueue():
        from app.tasks import generate_image_variants

        generate_image_variants.delay(model_label, object_id, source_name, sizes)

    transaction.on_commit(enqueue)


@receiver(post_delete)
def delete_user_image_files(sender, instance, **kwargs):
    if sender not in IMAGE_MODELS:
        return
    for field_name in (
        ('cover', 'cover_original')
        if sender is ColoringBook
        else ('image', 'original_image')
    ):
        field = getattr(instance, field_name, None)
        if field:
            source_name = field.name
            for size in VARIANT_SIZES:
                VARIANT_STORAGE.delete(variant_name(source_name, size))
            field.delete(save=False)
