from django.core.management.base import BaseCommand

from app.tasks import schedule_missing_image_variants


class Command(BaseCommand):
    help = 'Queue missing disposable image variants from display renditions.'

    def handle(self, *args, **options):
        schedule_missing_image_variants.delay()
        self.stdout.write(self.style.SUCCESS('Queued the resumable image variant backfill.'))
