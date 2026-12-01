from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from unittest.mock import patch

from django.db import connections
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from judge.models import Notification, Profile
from judge.models.tests.util import create_user
from judge.tasks.notifications import expire_notifications
from judge.utils.notifications import send_notification


class NotificationRetentionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = create_user('alice')
        cls.bob = create_user('bob')

    def seed_notification(self, title, created_at, *, read=False):
        notification = Notification.objects.create(recipient=self.alice.profile, title=title, read=read)
        Notification.objects.filter(pk=notification.pk).update(created_at=created_at)

    def test_send_prunes_oldest_across_both_read_states(self):
        now = timezone.now()
        alice = self.alice.profile
        bob = self.bob.profile
        Notification.objects.bulk_create([
            Notification(recipient=alice, title=f'Keep {i}', read=i % 2 == 0) for i in range(48)
        ])
        self.seed_notification('Oldest unread', now - timedelta(days=2))
        self.seed_notification('Second oldest, read', now - timedelta(days=1), read=True)
        Notification.objects.create(recipient=bob, title='Other inbox')

        send_notification([alice.pk], title='First new notification')
        self.assertEqual(alice.notifications.count(), 50)
        self.assertFalse(alice.notifications.filter(title='Oldest unread').exists())
        self.assertTrue(alice.notifications.filter(title='Second oldest, read').exists())
        self.assertEqual(alice.notifications.filter(read=False).count(), 25)

        send_notification([alice.pk], title='Second new notification')
        self.assertEqual(alice.notifications.count(), 50)
        self.assertFalse(alice.notifications.filter(title='Second oldest, read').exists())
        self.assertEqual(alice.notifications.filter(read=False).count(), 26)
        self.assertEqual(bob.notifications.get().title, 'Other inbox')

    def test_same_timestamp_uses_higher_id_as_newer(self):
        alice = self.alice.profile
        Notification.objects.bulk_create([
            Notification(recipient=alice, title=f'Notice {i}') for i in range(51)
        ])
        alice.notifications.update(created_at=timezone.now() - timedelta(days=1))
        survivors = list(alice.notifications.order_by('-pk').values_list('pk', flat=True)[:49])

        send_notification([alice.pk], title='Newest')

        self.assertEqual(alice.notifications.count(), 50)
        self.assertCountEqual(alice.notifications.exclude(title='Newest').values_list('pk', flat=True), survivors)

    @patch('judge.tasks.notifications.event.real', True)
    @patch('judge.utils.notifications.event.post', return_value=1)
    def test_expires_at_calendar_boundary_before_and_after_cleanup(self, post):
        def date(month, day, hour):
            return datetime(2026, month, day, hour, tzinfo=timezone.utc)

        self.seed_notification('Exactly expired', date(1, 30, 10))
        self.seed_notification('Shorter target month', date(1, 31, 9), read=True)
        self.seed_notification('Still unread', date(1, 30, 11))
        self.seed_notification('Still read', date(1, 31, 11), read=True)

        self.client.force_login(self.alice)
        with patch('judge.utils.notification_retention.timezone.now', return_value=date(4, 30, 10)):
            dropdown = self.client.get(reverse('notification_dropdown')).json()
            self.assertEqual(dropdown['unread_count'], 1)
            self.assertIn('Still unread', dropdown['items_html'])
            self.assertNotIn('Exactly expired', dropdown['items_html'])
            inbox = self.client.get(reverse('notification_list'))
            self.assertContains(inbox, 'Still read')
            self.assertNotContains(inbox, 'Shorter target month')
            self.assertEqual(Notification.objects.count(), 4)

            self.assertEqual(expire_notifications.run(), 2)
            self.assertEqual(expire_notifications.run(), 0)

        self.assertCountEqual(Notification.objects.values_list('title', flat=True), ['Still unread', 'Still read'])
        post.assert_called_once_with(Profile.get_notification_channel(), {'type': 'notification'})

    def test_expiry_when_creation_month_has_fewer_days(self):
        self.seed_notification('Expired February notice', datetime(2026, 2, 28, 23, tzinfo=timezone.utc))
        self.seed_notification('Unexpired March notice', datetime(2026, 3, 1, tzinfo=timezone.utc))

        with patch('judge.utils.notification_retention.timezone.now',
                   return_value=datetime(2026, 5, 31, 1, tzinfo=timezone.utc)):
            self.assertEqual(expire_notifications.run(), 1)

        self.assertEqual(Notification.objects.get().title, 'Unexpired March notice')


class NotificationRetentionConcurrencyTests(TransactionTestCase):
    @skipUnlessDBFeature('has_select_for_update')
    def test_concurrent_sends_preserve_cap(self):
        recipient_id = create_user('parallel').profile.pk
        Notification.objects.bulk_create([
            Notification(recipient_id=recipient_id, title=f'Older {i}') for i in range(50)
        ])
        start = Barrier(2, timeout=10)

        def send(title):
            try:
                start.wait()
                return send_notification([recipient_id], title=title)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(send, ('First concurrent send', 'Second concurrent send'))), [1, 1])

        history = Notification.objects.filter(recipient_id=recipient_id)
        self.assertEqual(history.count(), 50)
        self.assertEqual(history.filter(title__endswith='concurrent send').count(), 2)
