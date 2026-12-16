import asyncio
import json
import os
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from app.models import (
    ColoringBook,
    ColoringPage,
    ColoringSuggestion,
    ColoringWork,
    HealthUserPopulationAggregate,
    LogEntry,
    Marker,
    MarkerPalette,
    MarkerPaletteItem,
    RandomizerRun,
    StarDonation,
    TrackerUser,
    UserBook,
)
from app.marker_constants import MARKER_MANUFACTURERS
from app.page_import import parse_pages_json, sync_book_pages
from app.health_telemetry import expire_inactive_user_activity, record_user_activity
from app.health import _collect_data_metrics
from app.tasks import (
    retry_pending_donation_notifications,
    send_donation_notification,
    send_suggestion_notification,
    suggestion_notification_text,
)
from app.views import record_successful_donation, suggestion_fingerprint, validate_image_upload
from tracker_bot.main import copy_moderator_reply
from tracker_bot.telemetry import (
    _action_name,
    _persist_action_record,
)


class SuggestionTests(TransactionTestCase):
    @override_settings(DEBUG=True)
    @patch('app.views.send_suggestion_notification.delay')
    def test_suggestion_is_saved_and_rate_limited(self, enqueue):
        payload = {'title': 'Secret Garden', 'source_text': 'любой источник'}
        response = self.client.post(
            '/api/tracker/suggestions/?dev=true', payload, content_type='application/json'
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(ColoringSuggestion.objects.count(), 1)
        enqueue.assert_called_once()

        limited = self.client.post(
            '/api/tracker/suggestions/?dev=true', payload, content_type='application/json'
        )
        self.assertEqual(limited.status_code, 429)

        suggestion = ColoringSuggestion.objects.get()
        suggestion.created_at = timezone.now() - timedelta(seconds=31)
        suggestion.save(update_fields=('created_at',))
        duplicate = self.client.post(
            '/api/tracker/suggestions/?dev=true', payload, content_type='application/json'
        )
        self.assertEqual(duplicate.status_code, 409)

    def test_notification_escapes_user_text_and_has_links(self):
        user = TrackerUser.objects.create(
            telegram_id=123456,
            display_name='Имя <Фамилия>',
            username='name&tag',
        )
        suggestion = ColoringSuggestion.objects.create(
            user=user,
            title='<script>alert(1)</script>',
            source_text='https://example.test/?a=1&b=2',
            fingerprint=suggestion_fingerprint('title', 'source'),
        )
        with patch('app.tasks.get_runtime_setting', return_value='https://tracker.example/'):
            message = suggestion_notification_text(suggestion)
        self.assertIn('&lt;script&gt;', message)
        self.assertIn('&amp;', message)
        self.assertIn(f'admin/app/coloringsuggestion/{suggestion.pk}/change/', message)
        self.assertIn('tg://user?id=123456', message)
        self.assertIn('Ответьте на это сообщение', message)

    @patch('app.tasks._send_telegram_message', new_callable=AsyncMock)
    def test_notification_stores_group_message_reference(self, send_message):
        user = TrackerUser.objects.create(telegram_id=123456)
        suggestion = ColoringSuggestion.objects.create(
            user=user,
            title='Secret Garden',
            fingerprint=suggestion_fingerprint('title', 'source'),
        )
        send_message.return_value = SimpleNamespace(chat=SimpleNamespace(id=-10042), message_id=77)

        def runtime_setting(key, default='', **kwargs):
            return {
                'TELEGRAM_BOT_TOKEN': 'token',
                'TELEGRAM_SUGGESTIONS_CHAT_ID': '-10042',
                'TELEGRAM_WEBAPP_URL': 'https://tracker.example/',
            }.get(key, default)

        with patch('app.tasks.get_runtime_setting', side_effect=runtime_setting):
            self.assertTrue(send_suggestion_notification(suggestion.pk))

        suggestion.refresh_from_db()
        self.assertEqual(suggestion.moderation_chat_id, -10042)
        self.assertEqual(suggestion.moderation_message_id, 77)

    def test_group_reply_is_copied_to_the_requesting_user(self):
        user = TrackerUser.objects.create(telegram_id=123456)
        suggestion = ColoringSuggestion.objects.create(
            user=user,
            title='Secret Garden',
            fingerprint=suggestion_fingerprint('title', 'source'),
            moderation_chat_id=-10042,
            moderation_message_id=77,
        )
        message = SimpleNamespace(
            chat=SimpleNamespace(id=-10042),
            reply_to_message=SimpleNamespace(message_id=77),
            copy_to=AsyncMock(),
        )

        with patch('tracker_bot.main.configured_moderation_chat_id', return_value=-10042):
            asyncio.run(copy_moderator_reply(message))

        message.copy_to.assert_awaited_once_with(chat_id=123456)
        suggestion.refresh_from_db()
        self.assertIsNotNone(suggestion.reply_sent_at)
        self.assertEqual(suggestion.reply_error, '')


    def test_invalid_image_is_rejected(self):
        error = validate_image_upload(SimpleUploadedFile('bad.jpg', b'not an image'))
        self.assertIn('Не удалось распознать изображение', error)


class StarDonationTests(TransactionTestCase):
    @override_settings(DEBUG=True)
    def test_local_test_donation_has_no_invoice_and_can_be_completed(self):
        fractional = self.client.post(
            '/api/tracker/stars/invoice/?dev=true',
            {'amount': 37.5},
            content_type='application/json',
        )
        self.assertEqual(fractional.status_code, 400)

        response = self.client.post(
            '/api/tracker/stars/invoice/?dev=true',
            {'amount': 37},
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['test_mode'])
        self.assertEqual(response.json()['donation']['amount'], 37)
        donation_id = response.json()['donation']['id']

        completed = self.client.post(f'/api/tracker/stars/{donation_id}/test-complete/?dev=true')
        self.assertEqual(completed.status_code, 200)
        self.assertEqual(completed.json()['donation']['status'], StarDonation.STATUS_SUCCEEDED)

        repeated = self.client.post(f'/api/tracker/stars/{donation_id}/test-complete/?dev=true')
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(
            StarDonation.objects.get(pk=donation_id).status, StarDonation.STATUS_SUCCEEDED
        )

    @patch('app.views.send_donation_notification.delay')
    def test_successful_payment_is_idempotent(self, enqueue):
        user = TrackerUser.objects.create(telegram_id=987654)
        donation = StarDonation.objects.create(user=user, amount=10)
        payment = SimpleNamespace(
            currency='XTR',
            total_amount=10,
            telegram_payment_charge_id='charge-1',
            provider_payment_charge_id='',
        )

        self.assertTrue(record_successful_donation(donation.payload, user.telegram_id, payment))
        self.assertTrue(record_successful_donation(donation.payload, user.telegram_id, payment))
        donation.refresh_from_db()
        self.assertEqual(donation.status, StarDonation.STATUS_SUCCEEDED)
        self.assertEqual(
            StarDonation.objects.filter(status=StarDonation.STATUS_SUCCEEDED).count(), 1
        )
        enqueue.assert_called_once_with(donation.pk)

    @patch('app.tasks._send_telegram_message', new_callable=AsyncMock)
    def test_successful_donation_notifies_moderation_chat(self, send_message):
        user = TrackerUser.objects.create(
            telegram_id=987654,
            display_name='Имя <Фамилия>',
            username='supporter',
        )
        donation = StarDonation.objects.create(user=user, amount=25, status='succeeded')
        send_message.return_value = SimpleNamespace(chat=SimpleNamespace(id=-10042), message_id=88)

        with patch.dict(
            os.environ,
            {
                'TELEGRAM_BOT_TOKEN': 'token',
                'TELEGRAM_SUGGESTIONS_CHAT_ID': '-10042',
            },
        ):
            self.assertTrue(send_donation_notification(donation.pk))

        donation.refresh_from_db()
        self.assertEqual(donation.notification_chat_id, -10042)
        self.assertEqual(donation.notification_message_id, 88)
        self.assertTrue(donation.notification_sent_at)
        self.assertIn('&lt;Фамилия&gt;', send_message.call_args.args[0])
        self.assertIn('https://t.me/supporter', send_message.call_args.args[0])

    @patch('app.tasks.send_donation_notification.delay')
    def test_pending_donation_notification_is_requeued(self, enqueue):
        user = TrackerUser.objects.create(telegram_id=876543)
        pending = StarDonation.objects.create(user=user, amount=10, status='succeeded')
        sent = StarDonation.objects.create(user=user, amount=50, status='succeeded')
        sent.notification_sent_at = timezone.now()
        sent.save(update_fields=('notification_sent_at', 'updated_at'))
        StarDonation.objects.create(user=user, amount=100, is_test=True, status='succeeded')

        self.assertEqual(retry_pending_donation_notifications(), 1)
        enqueue.assert_called_once_with(pending.pk)


class RandomizerTests(TestCase):
    @override_settings(DEBUG=True)
    def test_randomizer_selects_unfinished_work_and_persists_cooldown(self):
        user = TrackerUser.objects.create(session_key='randomizer-user')
        book = ColoringBook.objects.create(title='Розы')
        finished_page = ColoringPage.objects.create(book=book, number=1)
        open_page = ColoringPage.objects.create(book=book, number=2)
        user_book = UserBook.objects.create(user=user, book=book)
        ColoringWork.objects.create(user_book=user_book, page=finished_page)

        with patch('app.views.tracker_identity', return_value=user):
            response = self.client.post('/api/tracker/randomizer/?dev=true')
            limited = self.client.post('/api/tracker/randomizer/?dev=true')

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['result']['page_id'], open_page.id)
        self.assertEqual(RandomizerRun.objects.count(), 1)
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited.json()['retry_after'], 3600)

    @override_settings(DEBUG=True)
    def test_book_scope_is_saved_in_randomizer_history(self):
        user = TrackerUser.objects.create(session_key='randomizer-user')
        book = ColoringBook.objects.create(title='Сад')
        page = ColoringPage.objects.create(book=book, number=1)
        user_book = UserBook.objects.create(user=user, book=book)

        with patch('app.views.tracker_identity', return_value=user):
            response = self.client.post(
                f'/api/tracker/randomizer/?user_book_id={user_book.id}&dev=true'
            )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['result']['page_id'], page.id)
        self.assertEqual(RandomizerRun.objects.get().user_book_id, user_book.id)


class TrackerStatsTests(TestCase):
    @override_settings(DEBUG=True)
    def test_spread_counts_as_one_work_in_tracker_totals(self):
        user = TrackerUser.objects.create(session_key='stats-user')
        book = ColoringBook.objects.create(title='Развороты')
        first = ColoringPage.objects.create(book=book, number=1)
        spread = ColoringPage.objects.create(book=book, number=2, spread_end=3)
        ColoringPage.objects.create(book=book, number=4)
        user_book = UserBook.objects.create(user=user, book=book)
        ColoringWork.objects.create(user_book=user_book, page=first)
        ColoringWork.objects.create(user_book=user_book, page=spread)

        with patch('app.views.tracker_identity', return_value=user):
            collection = self.client.get('/api/tracker/books/?dev=true').json()
            detail = self.client.get(f'/api/tracker/books/{user_book.id}/?dev=true').json()
            profile = self.client.get('/api/tracker/profile/?dev=true').json()

        self.assertEqual(collection['books'][0]['total'], 3)
        self.assertEqual(collection['books'][0]['done'], 2)
        self.assertEqual(collection['books'][0]['progress'], 67)
        self.assertEqual(detail['book']['total'], 3)
        self.assertEqual(len(detail['pages']), 3)
        self.assertEqual(profile['stats']['total'], 3)
        self.assertEqual(profile['stats']['completed'], 2)


class MarkerPaletteTests(TestCase):
    @override_settings(DEBUG=True)
    def test_marker_number_can_repeat_for_different_manufacturers(self):
        Marker.objects.create(number='599', symbol='✦', manufacturer='flysea')
        Marker.objects.create(number='599', symbol='✦', manufacturer='guangna')
        Marker.objects.create(number='599', symbol='✦', manufacturer='flysea', marker_type='pen')

        response = self.client.get('/api/tracker/markers/?q=599&dev=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {(marker['manufacturer'], marker['number']) for marker in response.json()['markers']},
            {('flysea', '599'), ('guangna', '599')},
        )
        self.assertEqual(
            {(marker['manufacturer'], marker['marker_type'], marker['number']) for marker in response.json()['markers']},
            {('flysea', 'marker', '599'), ('flysea', 'pen', '599'), ('guangna', 'marker', '599')},
        )
        self.assertEqual(
            [manufacturer['value'] for manufacturer in response.json()['manufacturers']],
            [code for code, _label in MARKER_MANUFACTURERS],
        )
        self.assertEqual(
            response.json()['marker_types'],
            [{'value': 'marker', 'label': 'Маркер'}, {'value': 'pen', 'label': 'Ручка'}],
        )

    @override_settings(DEBUG=True)
    def test_palette_keeps_symbol_per_palette_and_imports_anonymously(self):
        owner = TrackerUser.objects.create(session_key='marker-owner')
        guest = TrackerUser.objects.create(session_key='marker-guest')
        book = ColoringBook.objects.create(title='Палитра')
        page = ColoringPage.objects.create(book=book, number=1)
        owner_book = UserBook.objects.create(user=owner, book=book)
        guest_book = UserBook.objects.create(user=guest, book=book)
        marker = Marker.objects.create(number='599', symbol='✦', created_by=owner)
        source = MarkerPalette.objects.create(
            user_book=owner_book,
            page=page,
            fingerprint='source',
        )
        MarkerPaletteItem.objects.create(
            palette=source,
            marker=marker,
            symbol='❀',
            usage_level='medium',
        )

        with patch('app.views.tracker_identity', return_value=guest):
            shared = self.client.get(f'/api/tracker/books/{guest_book.id}/pages/{page.id}/palette/?dev=true')
        self.assertEqual(shared.status_code, 200)
        self.assertEqual(shared.json()['shared'][0]['items'][0]['symbol'], '❀')
        source_id = shared.json()['shared'][0]['id']

        with patch('app.views.tracker_identity', return_value=guest):
            imported = self.client.post(
                f'/api/tracker/books/{guest_book.id}/pages/{page.id}/palette/import/?dev=true',
                {'palette_id': source_id},
                content_type='application/json',
            )
        self.assertEqual(imported.status_code, 200)
        imported_item = MarkerPaletteItem.objects.get(palette__user_book=guest_book)
        self.assertEqual(imported_item.symbol, '❀')
        self.assertEqual(imported_item.marker_id, marker.id)
        self.assertEqual(imported_item.palette.imported_from_id, source.id)

    @override_settings(DEBUG=True)
    def test_palette_save_creates_shared_marker_from_number_and_stats_are_anonymous(self):
        user = TrackerUser.objects.create(session_key='marker-stats')
        book = ColoringBook.objects.create(title='Статистика маркеров')
        page = ColoringPage.objects.create(book=book, number=1)
        user_book = UserBook.objects.create(user=user, book=book)
        with patch('app.views.tracker_identity', return_value=user):
            saved = self.client.put(
                f'/api/tracker/books/{user_book.id}/pages/{page.id}/palette/?dev=true',
                {
                    'items': [
                        {'symbol': '☾', 'number': '599', 'manufacturer': 'flysea', 'marker_type': 'marker', 'usage_level': 'much'},
                        {'symbol': '◇', 'number': 'y34-a 2', 'manufacturer': 'flysea', 'marker_type': 'pen', 'usage_level': ''},
                    ]
                },
                content_type='application/json',
            )
            stats = self.client.get('/api/tracker/marker-stats/?dev=true')
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(Marker.objects.filter(number='599').count(), 1)
        self.assertTrue(Marker.objects.filter(number='Y34-A 2', manufacturer='flysea', marker_type='pen').exists())
        self.assertEqual(stats.status_code, 200)
        self.assertEqual(stats.json()['stats']['personal']['weighted_units'], 4)
        self.assertNotIn('username', stats.json()['stats']['global']['leaderboard'][0])

    @override_settings(DEBUG=True)
    def test_palette_rejects_invalid_marker_number(self):
        user = TrackerUser.objects.create(session_key='marker-validation')
        book = ColoringBook.objects.create(title='Проверка номера')
        page = ColoringPage.objects.create(book=book, number=1)
        user_book = UserBook.objects.create(user=user, book=book)
        with patch('app.views.tracker_identity', return_value=user):
            response = self.client.put(
                f'/api/tracker/books/{user_book.id}/pages/{page.id}/palette/?dev=true',
                {
                    'items': [
                        {'symbol': '✦', 'number': '599/blue', 'manufacturer': 'flysea', 'marker_type': 'marker'},
                    ]
                },
                content_type='application/json',
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn('английские буквы', response.json()['error'])


class PersonalBookTests(TestCase):
    @override_settings(DEBUG=True)
    def test_personal_book_is_created_with_pages_and_hidden_from_catalog(self):
        response = self.client.post(
            '/api/tracker/personal-books/?dev=true',
            {
                'title': 'Мой сад',
                'emoji': '🌷',
                'pages': [
                    {'number': 1, 'title': 'Начало'},
                    {'number': 2, 'spread_end': 3},
                ],
            },
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        user_book = UserBook.objects.get()
        self.assertTrue(user_book.book.is_personal)
        self.assertEqual(user_book.book.owner_id, user_book.user_id)
        self.assertEqual(user_book.book.report_icon, '🌷')
        self.assertEqual(user_book.book.pages.count(), 2)
        self.assertEqual(user_book.book.pages.get(number=2).page_count, 2)

        catalog = self.client.get('/api/tracker/catalog/?dev=true')
        self.assertEqual(catalog.status_code, 200)
        self.assertEqual(catalog.json()['books'], [])

    @override_settings(DEBUG=True)
    def test_personal_pages_reject_overlaps_and_allow_spreads(self):
        created = self.client.post(
            '/api/tracker/personal-books/?dev=true',
            {'title': 'Черновик', 'emoji': '🌸', 'pages': [{'number': 1}]},
            content_type='application/json',
        )
        user_book_id = created.json()['book']['id']
        overlap = self.client.post(
            f'/api/tracker/personal-books/{user_book_id}/pages/?dev=true',
            {'number': 1, 'spread_end': 2},
            content_type='application/json',
        )
        self.assertEqual(overlap.status_code, 400)
        added = self.client.post(
            f'/api/tracker/personal-books/{user_book_id}/pages/?dev=true',
            {'number': 2, 'spread_end': 3, 'title': 'Разворот'},
            content_type='application/json',
        )
        self.assertEqual(added.status_code, 201)
        self.assertEqual(added.json()['page']['label'], '2–3')

    @override_settings(DEBUG=True)
    def test_personal_book_allows_zero_pages_but_rejects_three_page_spread_and_over_limit(self):
        empty = self.client.post(
            '/api/tracker/personal-books/?dev=true',
            {'title': 'Пустая', 'emoji': '🌸', 'pages': []},
            content_type='application/json',
        )
        self.assertEqual(empty.status_code, 201)
        user_book_id = empty.json()['book']['id']
        profile = self.client.get('/api/tracker/profile/?dev=true')
        self.assertEqual(profile.status_code, 200)
        self.assertEqual(profile.json()['stats']['progress'], 0)

        invalid_spread = self.client.patch(
            f'/api/tracker/personal-books/{user_book_id}/?dev=true',
            {'pages': [{'id': None, 'number': 1, 'spread_end': 3}]},
            content_type='application/json',
        )
        self.assertEqual(invalid_spread.status_code, 400)
        self.assertIn('ровно из двух', invalid_spread.json()['error'])

        too_many = self.client.patch(
            f'/api/tracker/personal-books/{user_book_id}/?dev=true',
            {'pages': [{'id': None, 'number': number} for number in range(1, 302)]},
            content_type='application/json',
        )
        self.assertEqual(too_many.status_code, 400)
        self.assertIn('не больше 300', too_many.json()['error'])

        cleared = self.client.patch(
            f'/api/tracker/personal-books/{user_book_id}/?dev=true',
            {'pages': []},
            content_type='application/json',
        )
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(cleared.json()['book']['total'], 0)

    @override_settings(DEBUG=True)
    def test_personal_book_is_not_visible_to_another_user(self):
        created = self.client.post(
            '/api/tracker/personal-books/?dev=true',
            {'title': 'Только моя', 'emoji': '🦋', 'pages': [{'number': 1}]},
            content_type='application/json',
        )
        user_book_id = created.json()['book']['id']
        other_user = TrackerUser.objects.create(session_key='other-session')
        with patch('app.views.tracker_identity', return_value=other_user):
            response = self.client.get(f'/api/tracker/books/{user_book_id}/?dev=true')
            update = self.client.patch(
                f'/api/tracker/personal-books/{user_book_id}/?dev=true',
                {'title': 'Украденное имя', 'emoji': '🌹'},
                content_type='application/json',
            )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(update.status_code, 404)


class PageJsonImportTests(TestCase):
    def test_parser_accepts_pages_and_spreads(self):
        pages = parse_pages_json('{"1": "stitch", "2-3": "bebra"}')

        self.assertEqual(pages, [(1, None, 'stitch'), (2, 3, 'bebra')])

    def test_parser_rejects_overlapping_ranges(self):
        with self.assertRaisesMessage(ValidationError, 'пересекаются'):
            parse_pages_json('{"1-3": "one", "3": "three"}')

    def test_sync_replaces_pages_and_keeps_matching_page(self):
        book = ColoringBook.objects.create(title='Книга')
        first = ColoringPage.objects.create(book=book, number=1, title='old')
        ColoringPage.objects.create(book=book, number=2, title='to delete')
        ColoringPage.objects.create(book=book, number=4, title='to merge')

        result = sync_book_pages(book, parse_pages_json('{"1": "new", "3-4": "spread"}'))

        self.assertEqual(result, {'created': 1, 'updated': 1, 'deleted': 2, 'total': 2})
        first.refresh_from_db()
        self.assertEqual(first.title, 'new')
        self.assertEqual(first.spread_end, None)
        self.assertEqual(
            list(book.pages.values_list('number', 'spread_end', 'title')),
            [(1, None, 'new'), (3, 4, 'spread')],
        )

    def test_admin_import_page_synchronises_book(self):
        admin_user = get_user_model().objects.create_superuser(
            username='admin', email='admin@example.com', password='password'
        )
        self.client.force_login(admin_user)
        book = ColoringBook.objects.create(title='Книга')

        response = self.client.post(
            reverse('admin:app_coloringbook_pages_json', args=(book.pk,)),
            {'pages_json': '{"1": "stitch", "2-3": "bebra"}'},
        )

        self.assertRedirects(response, reverse('admin:app_coloringbook_change', args=(book.pk,)))
        self.assertEqual(book.pages.count(), 2)
        self.assertEqual(book.pages.get(number=2).spread_end, 3)


class UserActivityLogTests(TestCase):
    def test_health_counts_use_postgres_statistics_not_table_scans(self):
        metrics = _collect_data_metrics()

        self.assertEqual(metrics['status'], 'ok')
        self.assertEqual(metrics['count_source'], 'postgres_table_statistics_estimate')
        self.assertIn('pages', metrics['counts'])
        self.assertEqual(metrics['integrity_scan'], 'omitted_from_request_path')

    def test_liveness_probe_does_not_create_a_webapp_open_event(self):
        response = self.client.get('/health/live/')

        self.assertEqual(response.status_code, 200)
        self.assertFalse(LogEntry.objects.exists())

    @override_settings(DEBUG=True)
    def test_page_view_event_logs_route_without_payload(self):
        response = self.client.post(
            '/api/tracker/events/?dev=true',
            data=json.dumps({'event': 'page_view', 'route': '/catalog'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        entry = LogEntry.objects.get()
        self.assertEqual(entry.event_type, LogEntry.EVENT_PAGE_VIEW)
        self.assertEqual(entry.action, '/catalog')
        self.assertEqual(entry.method, 'POST')
        self.assertIsNotNone(entry.user_id)

    def test_health_activity_aggregate_tracks_unique_active_users(self):
        HealthUserPopulationAggregate.objects.get_or_create(pk=1)
        user = TrackerUser.objects.create(telegram_id=987654321)
        aggregate = HealthUserPopulationAggregate.objects.get(pk=1)
        self.assertEqual(aggregate.telegram_users_total, 1)

        now = timezone.now()
        record_user_activity(user, now=now)
        record_user_activity(user, now=now + timedelta(minutes=1))
        aggregate.refresh_from_db()
        self.assertEqual(aggregate.users_active_24h, 1)

        self.assertEqual(
            expire_inactive_user_activity(now=now + timedelta(hours=25)),
            1,
        )
        aggregate.refresh_from_db()
        self.assertEqual(aggregate.users_active_24h, 0)

    def test_documented_short_preview_route_uses_staff_protected_webapp(self):
        tracker_user = TrackerUser.objects.create(telegram_id=123456789)
        staff = get_user_model().objects.create_user(
            username='preview-staff', password='test-password', is_staff=True
        )
        self.client.force_login(staff)

        response = self.client.get(f'/{tracker_user.telegram_id}/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<div id="app"></div>', html=True)


class TelegramActionLoggingTests(TestCase):
    def test_bot_action_is_logged_without_message_text(self):
        telegram_user = SimpleNamespace(
            id=7654321,
            is_bot=False,
            first_name='Tracker',
            last_name=None,
            username='tracker_test',
        )
        update = SimpleNamespace(
            message=SimpleNamespace(
                from_user=telegram_user,
                successful_payment=None,
                text='/start private payload',
            ),
            edited_message=None,
            callback_query=None,
            pre_checkout_query=None,
        )

        _persist_action_record(telegram_user, _action_name(update), 200, 8)
        entry = LogEntry.objects.get(event_type=LogEntry.EVENT_TELEGRAM_ACTION)
        self.assertEqual(entry.action, '/start')
        self.assertNotIn('private payload', entry.action)
        self.assertEqual(entry.user.telegram_id, telegram_user.id)
