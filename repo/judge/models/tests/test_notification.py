from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import transaction
from django.test import Client, TestCase
from django.urls import reverse

from judge.models import Notification, Profile, Ticket
from judge.models.tests.util import create_user
from judge.utils.notifications import send_notification


class NotificationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = create_user('alice').profile
        cls.bob = create_user('bob').profile

    def test_send_command_creates_one_notification_per_recipient(self):
        output = StringIO()
        call_command('send_notification', '--to', 'alice', '--to', 'bob', '--to', 'alice', '--title', 'Test',
                     '--body', 'Hello', '--url', '/problems/', stdout=output)

        self.assertIn('Notifications sent: 2', output.getvalue())
        self.assertEqual(Notification.objects.filter(read=False).count(), 2)
        self.assertEqual(self.alice.notifications.get().url, '/problems/')

    def test_send_command_rejects_invalid_input_before_writing(self):
        with self.assertRaisesMessage(CommandError, 'No profile for: missing'):
            call_command('send_notification', '--to', 'alice', '--to', 'missing', '--title', 'Test')

        for url in ('https://example.com/', '//example.com/', '/\\example.com/', '/\n/example.com', 'javascript:foo()'):
            with self.subTest(url=url), self.assertRaises(CommandError):
                call_command('send_notification', '--to', 'alice', '--title', 'Test', '--url', url)

        self.assertFalse(Notification.objects.exists())

    @patch('judge.utils.notifications.event.real', True)
    @patch('judge.utils.notifications.event.post', return_value=1)
    def test_private_refresh_is_published_only_after_commit(self, post):
        with self.captureOnCommitCallbacks(execute=True):
            send_notification([self.alice.pk], title='Private title', body='Private body')
            post.assert_not_called()

        channel = Profile.get_notification_channel(self.alice.pk)
        self.assertNotEqual(channel, Profile.get_notification_channel(self.bob.pk))
        post.assert_called_once_with(channel, {'type': 'notification'})
        post.reset_mock()

        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            send_notification([self.bob.pk], title='Rolled back')
            transaction.set_rollback(True)

        post.assert_not_called()
        self.assertFalse(self.bob.notifications.exists())

    def test_dropdown_and_inbox_are_scoped_and_escape_text(self):
        send_notification([self.alice.pk], title='<script>alice()</script>', body='<b>private</b>', url='/problems/')
        send_notification([self.bob.pk], title='Only for Bob')
        self.client.force_login(self.alice.user)

        response = self.client.get(reverse('notification_dropdown'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(response.json()['unread_count'], 1)
        self.assertIn('&lt;script&gt;alice()&lt;/script&gt;', response.json()['items_html'])
        self.assertIn('&lt;b&gt;private&lt;/b&gt;', response.json()['items_html'])
        self.assertNotContains(response, 'Only for Bob')

        inbox = self.client.get(reverse('notification_list'))
        self.assertContains(inbox, 'id="notification-menu"')
        self.assertContains(inbox, '&lt;script&gt;alice()&lt;/script&gt;')
        self.assertNotContains(inbox, 'Only for Bob')

    def test_mark_read_requires_ownership_and_csrf(self):
        send_notification([self.alice.pk], title='Alice only')
        send_notification([self.alice.pk, self.bob.pk], title='Both')
        notification = self.alice.notifications.get(title='Alice only')
        mark_read = reverse('notification_mark_read')
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(client.get(reverse('notification_dropdown')).status_code, 302)

        client.force_login(self.bob.user)
        self.assertRedirects(client.post(mark_read, {'all': '1'}), mark_read, fetch_redirect_response=False)
        self.assertTrue(self.bob.notifications.filter(read=False).exists())
        token = client.get(reverse('notification_list')).cookies['csrftoken'].value
        response = client.post(mark_read, {'id': notification.pk}, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(client.post(mark_read, {'all': '1'}, HTTP_X_CSRFTOKEN=token).status_code, 302)
        self.assertEqual(self.alice.notifications.filter(read=False).count(), 2)
        self.assertFalse(self.bob.notifications.filter(read=False).exists())

        self.client.force_login(self.alice.user)
        response = self.client.post(mark_read, {'id': notification.pk}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.client.get(reverse('notification_dropdown')).json()['unread_count'], 1)
        read = self.client.get(reverse('notification_list'), {'status': 'read'})
        self.assertContains(read, 'Alice only')
        self.assertNotContains(read, 'Both')

    @patch('judge.views.ticket.on_new_ticket.delay')
    def test_creating_a_ticket_does_not_add_an_inbox_notification(self, task):
        self.client.force_login(self.alice.user)
        response = self.client.post(reverse('new_issue_ticket'), {
            'title': 'New ticket', 'body': 'Details', 'issue_url': 'https://example.com/',
        })

        self.assertEqual(response.status_code, 302)
        self.assertTrue(Ticket.objects.filter(title='New ticket').exists())
        task.assert_called_once()
        self.assertFalse(Notification.objects.exists())
