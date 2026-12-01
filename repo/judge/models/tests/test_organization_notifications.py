import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connections
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse

from judge.models import Notification, NotificationDispatch, Profile
from judge.models.tests.util import create_organization, create_user
from judge.utils.notifications import send_admin_notification


def seed_successful_dispatches(sender, organization, count):
    NotificationDispatch.objects.bulk_create([
        NotificationDispatch(id=uuid4(), sender=sender, organization=organization,
                             organization_name=organization.name, sent_count=1)
        for _ in range(count)
    ])


class OrganizationNotificationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = create_user('org-sender', user_permissions=('edit_organization_post',))
        cls.alice = create_user('alice')
        cls.bob = create_user('bob')
        cls.other_admin = create_user('other-admin', is_staff=True, is_superuser=True)
        cls.other_member = create_user('other-org-member')
        cls.org = create_organization('sending-org', paid_until=date(2100, 1, 1))
        cls.other = create_organization('other-org', paid_until=date(2100, 1, 1))
        cls.org.admins.add(cls.admin.profile)
        cls.org.members.add(cls.alice.profile, cls.bob.profile)
        cls.other.admins.add(cls.other_admin.profile)
        cls.other.members.add(cls.other_member.profile)

    def setUp(self):
        self.client.force_login(self.admin)
        self.send_url = reverse('organization_notification_send', args=[self.org.slug])
        self.preview_url = reverse('organization_notification_preview', args=[self.org.slug])

    def payload(self, **overrides):
        return {'dispatch_id': str(uuid4()), 'usernames': self.alice.username, 'title': 'Organization notice',
                'body': 'Hello members', 'url': '/problems/', **overrides}

    def test_paid_admin_link_is_directly_below_create_blog(self):
        home = self.client.get(self.org.get_absolute_url())
        create_blog = reverse('blog_post_create_organization', args=[self.org.slug])
        self.assertContains(home, self.send_url)
        self.assertRegex(home.content.decode(),
                         re.escape(create_blog) + r'"[^<]*>[^<]*</a>\s*</div>\s*<div>\s*<a href="' +
                         re.escape(self.send_url) + '"')
        self.assertEqual(self.client.get(self.send_url).status_code, 200)

    def test_members_and_admins_of_other_organizations_are_denied(self):
        for user in (self.alice, self.other_admin):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                self.assertNotContains(self.client.get(self.org.get_absolute_url()), self.send_url)
                self.assertEqual(self.client.get(self.send_url).status_code, 403)
                self.assertEqual(self.client.post(self.preview_url, self.payload()).status_code, 403)
                self.assertEqual(self.client.post(self.send_url, self.payload(send_to_all='on')).status_code, 403)
        self.assertFalse(NotificationDispatch.objects.exists())

    def test_free_org_blocks_access_and_temporary_paid_access_uses_existing_policy(self):
        org = self.org
        org.paid_until = date(2000, 1, 1)
        org.save(update_fields=['paid_until'])
        self.assertNotContains(self.client.get(org.get_absolute_url()), self.send_url)
        self.assertEqual(self.client.get(self.send_url).status_code, 403)
        self.assertEqual(self.client.post(self.preview_url, self.payload()).status_code, 403)
        self.assertEqual(self.client.post(self.send_url, self.payload()).status_code, 403)
        self.assertFalse(Notification.objects.exists())

        org.temporary_paid_until = date(2100, 1, 1)
        org.save(update_fields=['temporary_paid_until'])
        self.assertContains(self.client.get(org.get_absolute_url()), self.send_url)
        self.assertEqual(self.client.get(self.send_url).status_code, 200)

    def test_preview_and_send_only_use_current_members(self):
        payload = self.payload(usernames=' alice \n\nbob\nalice\nother-org-member\nmissing')
        preview = self.client.post(self.preview_url, payload)
        self.assertContains(preview, 'Found 2 recipients.')
        self.assertContains(preview, 'other-org-member')
        self.assertContains(preview, 'missing')
        self.assertFalse(Notification.objects.exists())
        self.assertFalse(NotificationDispatch.objects.exists())

        self.org.members.remove(self.bob.profile)
        response = self.client.post(self.send_url, payload, follow=True)
        self.assertContains(response, 'Sent to 1 user.')
        dispatch = NotificationDispatch.objects.get()
        self.assertEqual(dispatch.skipped_usernames, ['bob', 'other-org-member', 'missing'])
        self.assertEqual(dispatch.organization, self.org)
        self.assertEqual(dispatch.sender, self.admin)
        notification = Notification.objects.get()
        self.assertEqual(notification.recipient, self.alice.profile)
        self.assertEqual(notification.dispatch, dispatch)

    @patch('judge.utils.notifications.event.real', True)
    @patch('judge.utils.notifications.event.post', return_value=1)
    def test_send_to_all_excludes_sender_and_uses_private_channels(self, post):
        self.bob.profile.is_unlisted = True
        self.bob.profile.save(update_fields=['is_unlisted'])
        payload = self.payload(send_to_all='on', usernames='other-org-member')
        self.assertContains(self.client.post(self.preview_url, payload), 'Found 2 recipients.')
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.send_url, payload, follow=True)
        self.assertContains(response, 'Sent to 2 users.')
        profile_ids = [self.alice.profile.pk, self.bob.profile.pk]
        self.assertCountEqual(Notification.objects.values_list('recipient_id', flat=True), profile_ids)
        self.assertCountEqual([call.args for call in post.call_args_list], [
            (Profile.get_notification_channel(profile_id), {'type': 'notification'}) for profile_id in profile_ids
        ])

    def test_previous_preview_cannot_send_after_role_or_plan_changes(self):
        payload = self.payload()
        self.assertContains(self.client.post(self.preview_url, payload), 'Found 1 recipient.')
        self.org.admins.remove(self.admin.profile)
        self.assertEqual(self.client.post(self.send_url, payload).status_code, 403)

        self.org.admins.add(self.admin.profile)
        self.assertContains(self.client.post(self.preview_url, payload), 'Found 1 recipient.')
        self.org.paid_until = date(2000, 1, 1)
        self.org.save(update_fields=['paid_until'])
        self.assertEqual(self.client.post(self.send_url, payload).status_code, 403)
        self.assertFalse(Notification.objects.exists())

    def test_receipt_and_retry_are_bound_to_organization_and_sender(self):
        payload = self.payload()
        first = self.client.post(self.send_url, payload)
        second = self.client.post(self.send_url, payload)
        self.assertEqual(first.status_code, 302)
        self.assertEqual(first['Location'], second['Location'])
        self.assertEqual(Notification.objects.count(), 1)

        self.other.admins.add(self.admin.profile)
        other_send = reverse('organization_notification_send', args=[self.other.slug])
        other_receipt = reverse('organization_notification_sent', args=[self.other.slug, payload['dispatch_id']])
        self.assertEqual(self.client.post(other_send, payload).status_code, 403)
        self.assertEqual(self.client.get(other_receipt).status_code, 404)
        with self.assertRaises(PermissionDenied):
            send_admin_notification(self.admin, **{**payload, 'usernames': [self.alice.username]})

        self.org.admins.add(self.other_admin.profile)
        self.client.force_login(self.other_admin)
        self.assertEqual(self.client.get(first['Location']).status_code, 404)
        self.assertEqual(Notification.objects.count(), 1)

    def test_bell_and_inbox_show_organization_name_at_time_of_send(self):
        self.org.name = 'sending-org <b>label</b>'
        self.org.save(update_fields=['name'])
        self.assertEqual(self.client.post(self.send_url, self.payload()).status_code, 302)
        self.org.name = 'Renamed organization'
        self.org.save(update_fields=['name'])

        self.client.force_login(self.alice)
        system_notification = Notification.objects.create(recipient=self.alice.profile, title='Site notice')
        response = self.client.get(reverse('notification_list'))
        self.assertContains(response, 'From sending-org &lt;b&gt;label&lt;/b&gt;')
        self.assertContains(response, 'class="notification-item notification-unread"', count=1)
        self.assertContains(response, 'class="notification-item notification-unread notification-system"', count=1)
        self.assertContains(response, 'System notification', count=1)
        dropdown = self.client.get(reverse('notification_dropdown')).json()
        self.assertEqual(dropdown['unread_count'], 2)
        self.assertIn('From sending-org &lt;b&gt;label&lt;/b&gt;', dropdown['items_html'])
        self.assertEqual(dropdown['items_html'].count('notification-system'), 1)
        self.assertIn('System notification', dropdown['items_html'])

        notification = self.alice.profile.notifications.get(dispatch__isnull=False)
        self.client.post(reverse('notification_mark_read'), {'id': notification.pk})
        self.client.post(reverse('notification_mark_read'), {'id': system_notification.pk})
        read_inbox = self.client.get(reverse('notification_list'), {'status': 'read'})
        self.assertContains(read_inbox, 'class="notification-item notification-system"', count=1)
        self.assertContains(read_inbox, 'class="notification-item"', count=1)

    def test_daily_limit_counts_successful_sends_and_keeps_retries_idempotent(self):
        self.assertContains(self.client.get(self.send_url), '20/20 sends left today')
        self.assertContains(self.client.post(self.preview_url, self.payload()), '20/20 sends left today')
        empty = self.client.post(self.send_url, self.payload(usernames='missing'), follow=True)
        self.assertContains(empty, 'No notifications were sent.')
        self.assertContains(empty, '20/20 sends left today')

        seed_successful_dispatches(self.admin, self.org, 19)
        self.assertContains(self.client.get(self.send_url), '1/20 sends left today')
        payload = self.payload(send_to_all='on')
        sent = self.client.post(self.send_url, payload)
        self.assertEqual(sent.status_code, 302)
        receipt = self.client.get(sent['Location'])
        self.assertContains(receipt, 'Sent to 2 users.')
        self.assertContains(receipt, '0/20 sends left today')
        self.assertContains(receipt, 'aria-describedby="organization-notification-quota" disabled')

        blocked = self.client.post(self.send_url, self.payload())
        self.assertContains(blocked, 'You have reached the daily organization notification limit.')
        self.assertContains(blocked, '0/20 sends left today')
        self.assertContains(self.client.post(self.preview_url, self.payload()), '0/20 sends left today')
        self.assertRedirects(self.client.post(self.send_url, payload), sent['Location'])
        self.assertEqual(Notification.objects.count(), 2)
        self.assertEqual(NotificationDispatch.objects.count(), 21)

    def test_daily_limit_is_per_admin_and_organization(self):
        seed_successful_dispatches(self.admin, self.org, 20)
        self.other.admins.add(self.admin.profile)
        self.org.admins.add(self.other_admin.profile)

        other_send = reverse('organization_notification_send', args=[self.other.slug])
        self.assertContains(self.client.get(other_send), '20/20 sends left today')
        other_org_sent = self.client.post(other_send, self.payload(usernames=self.other_member.username), follow=True)
        self.assertContains(other_org_sent, '19/20 sends left today')
        self.assertContains(self.client.get(self.send_url), '0/20 sends left today')

        self.client.force_login(self.other_admin)
        self.assertContains(self.client.get(self.send_url), '20/20 sends left today')
        self.assertContains(self.client.post(self.send_url, self.payload(), follow=True), '19/20 sends left today')

    def test_daily_limit_resets_at_midnight_in_vietnam(self):
        midnight = datetime(2026, 12, 1, 17, tzinfo=timezone.utc)
        with patch('django.utils.timezone.now', return_value=midnight - timedelta(microseconds=1)):
            seed_successful_dispatches(self.admin, self.org, 20)
            self.assertContains(self.client.get(self.send_url), '0/20 sends left today')

        with patch('django.utils.timezone.now', return_value=midnight):
            self.assertContains(self.client.get(self.send_url), '20/20 sends left today')
            self.assertContains(self.client.post(self.send_url, self.payload(), follow=True), '19/20 sends left today')


class OrganizationNotificationQuotaConcurrencyTests(TransactionTestCase):
    @skipUnlessDBFeature('has_select_for_update')
    def test_only_one_concurrent_send_can_use_the_last_slot(self):
        admin = create_user('quota-admin')
        member = create_user('quota-member')
        org = create_organization('quota-org', paid_until=date(2100, 1, 1))
        org.admins.add(admin.profile)
        org.members.add(member.profile)
        seed_successful_dispatches(admin, org, 19)
        start = Barrier(2, timeout=10)

        def send(dispatch_id):
            try:
                start.wait()
                dispatch = send_admin_notification(admin, dispatch_id=dispatch_id, organization=org,
                                                   usernames=[member.username], title='Notice', body='', url='')
                return dispatch.sent_count
            except ValidationError as exc:
                return exc.messages[0]
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(send, (uuid4(), uuid4())),
                                  [1, 'You have reached the daily organization notification limit.'])
        self.assertEqual(NotificationDispatch.objects.filter(organization=org, sender=admin).count(), 20)
        self.assertEqual(Notification.objects.filter(recipient=member.profile).count(), 1)
