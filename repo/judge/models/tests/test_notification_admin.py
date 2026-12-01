from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import Group, Permission
from django.test import Client, TestCase
from django.urls import reverse

from judge.models import Notification, NotificationDispatch, Profile
from judge.models.tests.util import create_user


class NotificationAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = create_user('alice')
        cls.bob = create_user('bob')
        cls.superuser = create_user('superuser', is_staff=True, is_superuser=True)
        cls.staff = create_user('sender', is_staff=True)
        cls.other_staff = create_user('other-sender', is_staff=True)
        cls.restricted_staff = create_user('restricted', is_staff=True)
        cls.send_permission = Permission.objects.get(
            content_type__app_label='judge', content_type__model='notification', codename='send_notification',
        )
        group = Group.objects.create(name='Notification senders')
        group.permissions.add(cls.send_permission)
        cls.staff.groups.add(group)
        cls.other_staff.user_permissions.add(cls.send_permission)
        cls.alice.user_permissions.add(cls.send_permission)
        cls.restricted_staff.user_permissions.add(Permission.objects.get(
            content_type__app_label='judge', content_type__model='notification', codename='add_notification',
        ))
        cls.send_url = reverse('admin:judge_notification_changelist')

    def payload(self, **overrides):
        return {'dispatch_id': uuid4(), 'usernames': 'alice', 'title': 'Admin notice', 'body': 'Hello',
                'url': '/problems/', **overrides}

    def test_send_permission_controls_menu_get_and_post(self):
        add_url = reverse('admin:judge_notification_add')
        index_url = reverse('admin:index')
        for user in (self.superuser, self.staff, self.other_staff):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                self.assertContains(self.client.get(index_url), self.send_url)
                self.assertContains(self.client.get(self.send_url), 'name="usernames"')
                self.assertContains(self.client.get(add_url), 'name="usernames"')

        self.client.force_login(self.restricted_staff)
        self.assertNotContains(self.client.get(index_url), self.send_url)
        self.assertEqual(self.client.get(self.send_url).status_code, 403)
        self.assertEqual(self.client.post(self.send_url, self.payload()).status_code, 403)
        self.assertEqual(self.client.post(self.send_url, self.payload(preview='1')).status_code, 403)
        self.assertEqual(self.client.post(self.send_url, self.payload(send_to_all='on')).status_code, 403)
        self.assertEqual(self.client.get(add_url).status_code, 403)
        self.assertFalse(Notification.objects.exists())

        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(self.send_url).status_code, 302)

    def test_preview_checks_names_without_sending(self):
        self.client.force_login(self.staff)
        payload = self.payload(usernames='alice\nunknown\nalice')
        response = self.client.post(self.send_url, {**payload, 'preview': '1'})

        self.assertContains(response, 'Found 1 recipient.')
        self.assertContains(response, '<li>unknown</li>', html=True)
        self.assertContains(response, str(payload['dispatch_id']))
        self.assertFalse(Notification.objects.exists())
        self.assertFalse(NotificationDispatch.objects.exists())

    def test_send_skips_unknown_and_blank_lines_and_deduplicates(self):
        self.client.force_login(self.staff)
        payload = self.payload(usernames=' alice \r\nmissing\n \nbob\nalice\n<script>missing</script>')

        response = self.client.post(self.send_url, payload, follow=True)

        self.assertContains(response, 'Sent to 2 users.')
        self.assertContains(response, '<li>missing</li>', html=True)
        self.assertContains(response, '&lt;script&gt;missing&lt;/script&gt;')
        self.assertNotContains(response, '<script>missing</script>')
        self.assertCountEqual(Notification.objects.values_list('recipient_id', flat=True),
                              (self.alice.profile.pk, self.bob.profile.pk))
        self.assertEqual(self.alice.profile.notifications.get().url, '/problems/')
        dispatch = NotificationDispatch.objects.get(pk=payload['dispatch_id'])
        self.assertEqual(dispatch.sender, self.staff)
        self.assertEqual(dispatch.sent_count, 2)
        self.assertEqual(dispatch.skipped_usernames, ['missing', '<script>missing</script>'])

    def test_all_unknown_reports_zero(self):
        self.client.force_login(self.superuser)
        response = self.client.post(self.send_url, self.payload(usernames='unknown'), follow=True)

        self.assertContains(response, 'No notifications were sent.')
        self.assertContains(response, '<li>unknown</li>', html=True)
        self.assertFalse(Notification.objects.exists())
        self.assertEqual(NotificationDispatch.objects.get().sent_count, 0)

    def test_empty_username_list_requires_explicit_broadcast_selection(self):
        self.client.force_login(self.staff)
        response = self.client.post(self.send_url, self.payload(usernames='\n  \n'))

        self.assertContains(response, 'Enter at least one username.')
        self.assertFalse(NotificationDispatch.objects.exists())
        self.assertFalse(Notification.objects.exists())

    def test_broadcast_preview_excludes_sender_and_does_not_send(self):
        self.client.force_login(self.staff)
        expected_count = Profile.objects.exclude(user_id=self.staff.pk).count()
        payload = self.payload(send_to_all='on', usernames='', preview='1')
        response = self.client.post(self.send_url, payload)

        self.assertContains(response, f'Found {expected_count} recipients.')
        self.assertFalse(NotificationDispatch.objects.exists())
        self.assertFalse(Notification.objects.exists())

    @patch('judge.utils.notifications.event.real', True)
    @patch('judge.utils.notifications.event.post', return_value=1)
    def test_broadcast_excludes_sender_and_only_publishes_one_refresh_after_commit(self, post):
        create_user('inactive', is_active=False)
        self.client.force_login(self.staff)
        expected = list(Profile.objects.exclude(user_id=self.staff.pk).values_list('pk', flat=True))
        payload = self.payload(send_to_all='on', usernames='sender\nunknown')

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.send_url, payload, follow=True)
            post.assert_not_called()

        self.assertContains(response, f'Sent to {len(expected)} users.')
        self.assertCountEqual(Notification.objects.values_list('recipient_id', flat=True), expected)
        dispatch = NotificationDispatch.objects.get(pk=payload['dispatch_id'])
        self.assertEqual(dispatch.sent_count, len(expected))
        self.assertEqual(dispatch.skipped_usernames, [])
        channel = Profile.get_notification_channel()
        self.assertNotEqual(channel, self.staff.profile.notification_channel)
        post.assert_called_once_with(channel, {'type': 'notification'})

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.send_url, payload)

        self.assertEqual(Notification.objects.count(), len(expected))
        post.assert_called_once()

    def test_retry_uses_original_receipt_and_cannot_be_claimed_by_another_staff_member(self):
        self.client.force_login(self.staff)
        payload = self.payload()
        first = self.client.post(self.send_url, payload)
        retry = self.client.post(self.send_url, {**payload, 'usernames': 'bob'})

        self.assertEqual(first.status_code, 302)
        self.assertEqual(retry['Location'], first['Location'])
        self.assertEqual(NotificationDispatch.objects.count(), 1)
        self.assertEqual(Notification.objects.get().recipient, self.alice.profile)

        self.client.force_login(self.other_staff)
        self.assertEqual(self.client.post(self.send_url, payload).status_code, 403)
        self.assertEqual(self.client.get(first['Location']).status_code, 404)
        self.assertEqual(Notification.objects.count(), 1)

    def test_invalid_link_does_not_consume_dispatch_id(self):
        self.client.force_login(self.staff)
        payload = self.payload(url='//example.org/')
        response = self.client.post(self.send_url, payload)

        self.assertContains(response, 'The notification link must be a path on this site.')
        self.assertFalse(Notification.objects.exists())
        self.assertFalse(NotificationDispatch.objects.exists())
        self.assertEqual(self.client.post(self.send_url, {**payload, 'url': '/'}).status_code, 302)
        self.assertEqual(Notification.objects.count(), 1)

    def test_post_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.staff)
        payload = self.payload()

        response = client.post(self.send_url, payload)
        self.assertRedirects(response, self.send_url, fetch_redirect_response=False)
        self.assertFalse(Notification.objects.exists())

        token = client.get(self.send_url).cookies['csrftoken'].value
        response = client.post(self.send_url, payload, HTTP_X_CSRFTOKEN=token)
        self.assertRedirects(response, reverse('admin:judge_notification_sent', args=[payload['dispatch_id']]))
        self.assertEqual(Notification.objects.count(), 1)
