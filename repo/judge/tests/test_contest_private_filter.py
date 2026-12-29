from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from judge.models import ContestTag
from judge.models.tests.util import create_contest, create_organization, create_user


class ContestPrivateFilterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.editor = create_user('editor')
        cls.other = create_user('other')
        cls.org = create_organization('club')
        cls.editor.profile.organizations.add(cls.org)
        cls.tag = ContestTag.objects.create(name='round', color='#123456')
        now = timezone.now()
        private = dict(is_visible=True, is_organization_private=True, organizations=(cls.org.name,),
                       tags=(cls.tag.name,))
        cls.authored = create_contest('own_round', authors=('editor',), start_time=now - timedelta(hours=1),
                                      end_time=now + timedelta(hours=1), **private)
        cls.curated = create_contest('curated_round', curators=('editor',), is_private=True,
                                     start_time=now + timedelta(days=1), **private)
        cls.unrelated = create_contest('other_round', authors=('other',), start_time=cls.authored.start_time,
                                       end_time=cls.authored.end_time, **private)

    def setUp(self):
        self.client.defaults['HTTP_HOST'] = 'localhost'
        self.url = reverse('contest_list')

    def test_filter_keeps_editors_and_persists_across_views(self):
        self.client.force_login(self.editor)
        self.assertContains(self.client.get(self.url), self.unrelated.name)
        response = self.client.get(self.url, {'hide_private_contests': 'true'})
        self.assertContains(response, self.authored.name)
        self.assertContains(response, self.curated.name)
        self.assertNotContains(response, self.unrelated.name)

        start = timezone.localtime(self.authored.start_time)
        for url in (self.url, reverse('contest_list_by_tag', args=[self.tag.name]),
                    reverse('contest_calendar', args=[start.year, start.month]), reverse('contest_ical')):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertContains(response, self.authored.name)
                self.assertNotContains(response, self.unrelated.name)

        org_url = reverse('contest_list_organization', args=[self.org.slug])
        self.assertContains(self.client.get(org_url), self.unrelated.name)
        self.assertContains(self.client.get(self.url, {'hide_private_contests': 'false'}), self.unrelated.name)

    def test_past_contest_appears_once_for_editor_outside_organization(self):
        past = create_contest(
            'past_round', is_visible=True, is_organization_private=True, organizations=(self.org.name,),
            authors=('editor', 'other'), curators=('editor', 'other'), end_time=timezone.now() - timedelta(days=1),
        )
        self.client.force_login(self.other)
        response = self.client.get(self.url, {'hide_private_contests': 'true', 'search': past.key})
        self.assertEqual(list(response.context['past_contests']), [past])
        self.assertEqual(response.context['paginator'].count, 1)

    def test_invited_contestant_keeps_member_only_and_testing_contests(self):
        now = timezone.now()
        invited = dict(is_visible=True, private_contestants=(self.editor.username,))
        private = create_contest('member_round', is_private=True, **invited)
        testing = create_contest('testing_round', testing_start_time=now - timedelta(hours=1),
                                 start_time=now + timedelta(hours=1), **invited)
        self.client.force_login(self.editor)
        response = self.client.get(self.url, {'hide_private_contests': 'true'})
        self.assertContains(response, private.name)
        self.assertContains(response, testing.name)

    def test_only_authors_and_curators_bypass_the_organization_filter(self):
        tester = create_user('tester')
        self.authored.testers.add(tester.profile)
        public = create_contest('public_round', is_visible=True)
        for user in (None, tester, create_user('admin', is_superuser=True)):
            with self.subTest(user=user):
                if user:
                    self.client.force_login(user)
                    unfiltered = self.client.get(self.url, {'hide_private_contests': 'false'})
                    self.assertContains(unfiltered, self.authored.name)
                response = self.client.get(self.url, {'hide_private_contests': 'true'})
                self.assertNotContains(response, self.authored.name)
                self.assertContains(response, public.name)
