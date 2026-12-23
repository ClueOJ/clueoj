from django.apps import apps
from django.core.management import get_commands
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import NoReverseMatch, Resolver404, resolve, reverse

from judge.models import Problem, Submission
from judge.models.tests.util import create_contest, create_organization, create_user


@override_settings(VNOJ_IGNORED_ORGANIZATION_SUBDOMAINS=['testserver'])
class RetiredOJStatsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.org = create_organization('retired-stats')
        cls.member = create_user('stats-member')
        cls.admin = create_user('stats-admin', is_staff=True, is_superuser=True)

    def test_report_routes_are_unregistered(self):
        for name in ('status_oj', 'stats_data_all'):
            with self.subTest(name=name), self.assertRaises(NoReverseMatch):
                reverse(name)
        for path in ('/status/oj', '/status/oj/', '/stats/data/all', '/stats/data/all/'):
            with self.subTest(path=path), self.assertRaises(Resolver404):
                resolve(path)

    def test_old_page_and_valid_report_post_cannot_query_report_tables(self):
        dates = {'start_date': '2025-01-01T00:00:00Z', 'end_date': '2026-01-01T00:00:00Z', 'utc_offset': '420'}
        for user in (None, self.member, self.admin):
            client = Client(enforce_csrf_checks=True)
            if user:
                client.force_login(user)
            client.get(reverse('status_all'))
            token = client.cookies['csrftoken'].value
            for suffix in ('', '/'):
                with self.subTest(user=user, suffix=suffix):
                    with CaptureQueriesContext(connection) as queries:
                        page = client.get('/status/oj' + suffix)
                        report = client.post('/stats/data/all' + suffix, dates, HTTP_X_CSRFTOKEN=token)
                    self.assertEqual(page.status_code, 404)
                    self.assertEqual(report.status_code, 404)
                    # Django's normal 404 handling can still read sessions, redirects and flatpages.
                    sql = '\n'.join(query['sql'] for query in queries)
                    for model in (Submission, Problem):
                        self.assertNotIn('FROM ' + connection.ops.quote_name(model._meta.db_table), sql)

    def test_status_tabs_retain_superuser_permissions(self):
        for user in (self.member, self.admin):
            with self.subTest(user=user):
                self.client.force_login(user)
                page = self.client.get(reverse('status_all'))
                self.assertNotContains(page, '/status/oj/')
                self.assertContains(page, 'href="%s"' % reverse('runtime_list'))
                self.assertNotContains(page, '/judging-usage/')
                for name in ('admin_tools', 'status_storage', 'status_test_data_usage'):
                    self.assertContains(page, 'href="%s"' % reverse(name), count=int(user.is_superuser))

    def test_judging_reports_and_backfill_are_retired(self):
        self.assertNotIn('backfill_judging_usage', get_commands())
        with self.assertRaises(LookupError):
            apps.get_model('judge', 'JudgingUsageDaily')
        for name, args, path in (
            ('status_judging_usage', [], '/status/judging-usage'),
            ('organization_judging_usage', [self.org.slug], '/organization/%s/judging-usage' % self.org.slug),
        ):
            with self.assertRaises(NoReverseMatch):
                reverse(name, args=args)
            for suffix in ('', '/'):
                with self.assertRaises(Resolver404):
                    resolve(path + suffix)
                for user in (None, self.member, self.admin):
                    client = Client()
                    if user:
                        client.force_login(user)
                    with self.subTest(name=name, suffix=suffix, user=user):
                        with CaptureQueriesContext(connection) as queries:
                            self.assertEqual(client.get(path + suffix, {'start': '2026-01-01'}).status_code, 404)
                        self.assertFalse(any('judge_judgingusagedaily' in q['sql'].lower() for q in queries))

    def test_organization_keeps_test_data_but_no_judging_links(self):
        for user in (self.member, self.admin):
            self.client.force_login(user)
            report = reverse('organization_test_data_usage', args=[self.org.slug])
            page = self.client.get(reverse('organization_home', args=[self.org.slug]))
            self.assertNotContains(page, '/judging-usage/')
            if user.is_superuser:
                self.assertContains(page, report)
            else:
                self.assertNotContains(page, report)

    def test_contest_statistics_still_render(self):
        contest = create_contest('stats', is_visible=True)
        self.client.force_login(self.admin)
        page = self.client.get(reverse('contest_stats', args=[contest.key]))
        for chart in ('problem-status-count', 'problem-ac-rate', 'language-count', 'language-ac-rate'):
            self.assertContains(page, 'id="%s"' % chart)
