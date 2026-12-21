import json

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from lxml import html

from judge.models import Contest, ContestPublicRankingLink
from judge.models.tests.util import (CommonDataMixin, create_contest, create_contest_participation,
                                     create_organization, create_user)


@override_settings(VNOJ_IGNORED_ORGANIZATION_SUBDOMAINS=['testserver'])
class RankingOrganizationFilterTest(CommonDataMixin, TestCase):
    ranking_routes = ('contest_ranking', 'contest_conservative')

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.editor = create_user(username='ranking_editor', is_staff=True, user_permissions=('edit_own_contest',))
        cls.contest = create_contest(key='organization_filter', is_visible=True, authors=(cls.editor.username,),
                                     scoreboard_cache_timeout=120, ranking_access_code='ranking-code',
                                     conservative_state='ON')
        cls.link = ContestPublicRankingLink.create_for(cls.contest)
        cls.hidden = create_organization(name='Hidden <Team> & School\'s "Group"', slug='hidden-team',
                                         short_name='Team')
        cls.second_hidden = create_organization(name='Another Hidden School', slug='another-school', short_name='Team')
        cls.public = create_organization(name='Public School', slug='public-school', short_name='Team',
                                         is_unlisted=False)
        cls.outside = create_organization(name='Outside School', slug='outside-school')

        cls.hidden_only = cls.users['normal']
        cls.mixed = create_user(username='mixed_memberships')
        cls.no_organization = create_user(username='no_organization')
        cls.hidden_only.profile.organizations.add(cls.hidden)
        cls.mixed.profile.organizations.add(cls.hidden, cls.second_hidden, cls.public)
        cls.editor.profile.organizations.add(cls.outside)
        for user in (cls.hidden_only, cls.mixed, cls.no_organization):
            create_contest_participation(contest=cls.contest, user=user.profile)

    def setUp(self):
        super().setUp()
        cache.clear()

    def assert_public_filter(self, response):
        self.assertContains(response, 'id="ranking-table"')
        table, = html.fromstring(response.content.decode()).xpath('//table[@id="ranking-table"]')
        self.assertIsNone(table.get('data-organization-filter-options'))
        self.assertFalse(table.xpath('.//tr[@data-organization-filter-ids]'))
        self.assertNotContains(response, self.hidden.slug)
        self.assertNotContains(response, self.second_hidden.name)

    def test_superuser_sees_memberships_on_both_rankings_and_raw_refresh(self):
        self.client.force_login(self.users['superuser'])
        for route in self.ranking_routes:
            for params in ({}, {'raw': ''}):
                with self.subTest(route=route, params=params):
                    response = self.client.get(reverse(route, args=[self.contest.key]), params)
                    self.assertEqual(response.status_code, 200)
                    self.assertIn('private', response['Cache-Control'])
                    self.assertIn('no-store', response['Cache-Control'])
                    table, = html.fromstring(response.content.decode()).xpath('//table[@id="ranking-table"]')
                    options = {opt['id']: opt for opt in json.loads(table.get('data-organization-filter-options'))}
                    self.assertEqual(set(options), {self.hidden.pk, self.second_hidden.pk, self.public.pk})
                    self.assertEqual(options[self.hidden.pk]['name'], self.hidden.name)
                    self.assertTrue(options[self.hidden.pk]['hidden'])
                    self.assertFalse(options[self.public.pk]['hidden'])
                    for user, organizations in (
                        (self.hidden_only, (self.hidden,)),
                        (self.mixed, (self.hidden, self.second_hidden, self.public)),
                        (self.no_organization, ()),
                    ):
                        row, = table.xpath('.//tr[@id=$id]', id='user-' + user.username)
                        ids = row.get('data-organization-filter-ids').split(',')
                        self.assertEqual({int(pk) for pk in ids if pk}, {org.pk for org in organizations})
                    public_links = table.xpath('.//span[@class="organization"]/a/@href')
                    self.assertEqual(public_links, [self.public.get_absolute_url()])

    def test_shared_cache_does_not_expose_hidden_memberships(self):
        for route in self.ranking_routes:
            url = reverse(route, args=[self.contest.key])
            self.client.logout()
            self.assert_public_filter(self.client.get(url, {'raw': ''}))

            self.client.force_login(self.users['superuser'])
            self.assertContains(self.client.get(url, {'raw': ''}), 'data-organization-filter-options')
            self.client.logout()

            for viewer in (None, self.mixed, self.editor):
                for params in ({}, {'raw': ''}):
                    with self.subTest(route=route, viewer=viewer, params=params):
                        if viewer is not None:
                            self.client.force_login(viewer)
                        self.assert_public_filter(self.client.get(url, params))
                self.client.logout()

    def test_sharing_routes_use_public_filter_even_for_superuser(self):
        self.client.force_login(self.users['superuser'])
        routes = (
            ('public_ranking', self.link.token, {}),
            ('public_conservative_ranking', self.link.token, {}),
            ('contest_public_ranking', self.contest.key, {'code': self.contest.ranking_access_code}),
        )
        for route, key, params in routes:
            for query in (params, dict(params, raw='')):
                with self.subTest(route=route, query=query):
                    self.assert_public_filter(self.client.get(reverse(route, args=[key]), query))

    def test_own_only_rankings_use_public_filter(self):
        Contest.objects.filter(pk=self.contest.pk).update(scoreboard_visibility=Contest.SCOREBOARD_HIDDEN,
                                                          conservative_visibility=Contest.CONSERVATIVE_OWN)
        profile = self.hidden_only.profile
        profile.current_contest = self.contest.users.get(user=profile)
        profile.save(update_fields=['current_contest'])
        self.client.force_login(self.hidden_only)
        for route in self.ranking_routes:
            for params in ({}, {'raw': ''}):
                with self.subTest(route=route, params=params):
                    response = self.client.get(reverse(route, args=[self.contest.key]), params)
                    self.assert_public_filter(response)
                    self.assertContains(response, f'id="user-{self.hidden_only.username}"')
                    self.assertNotContains(response, f'id="user-{self.mixed.username}"')
