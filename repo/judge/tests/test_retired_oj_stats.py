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
        cls.org_admin = create_user('stats-org-admin')
        cls.org = create_organization('retired-stats', admins=[cls.org_admin.username])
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

    def test_judging_model_and_backfill_are_retired(self):
        self.assertNotIn('backfill_judging_usage', get_commands())
        with self.assertRaises(LookupError):
            apps.get_model('judge', 'JudgingUsageDaily')

    def test_usage_reports_and_aliases_are_unregistered(self):
        slug = self.org.slug
        paths = []
        for name, args, path in (
            ('status_judging_usage', [], '/status/judging-usage'),
            ('organization_judging_usage', [slug], '/organization/%s/judging-usage' % slug),
            ('status_test_data_usage', [], '/status/test-data'),
            ('status_storage_orgs', [], '/status/storage/orgs'),
            ('organization_test_data_usage', [slug], '/organization/%s/test-data' % slug),
            ('organization_storage', [slug], '/organization/%s/storage' % slug),
        ):
            with self.subTest(name=name), self.assertRaises(NoReverseMatch):
                reverse(name, args=args)
            for url in (path, path + '/'):
                with self.subTest(url=url), self.assertRaises(Resolver404):
                    resolve(url)
                paths.append(url)

        # Normal 404 processing can still read sessions, redirects and flatpages.
        for user in (None, self.member, self.org_admin, self.admin):
            client = Client()
            if user:
                client.force_login(user)
            for url in paths:
                params = ({'start': '2026-01-01'} if 'judging-usage' in url
                          else {'organization': 'unassigned', 'page': 2})
                with self.subTest(url=url, user=user):
                    with CaptureQueriesContext(connection) as queries:
                        response = client.get(url, params)
                    self.assertEqual(response.status_code, 404)
                    sql = '\n'.join(q['sql'].lower() for q in queries)
                    for table in ('judge_judgingusagedaily', 'judge_problemtestcase', 'judge_problemtestdatausage'):
                        self.assertNotIn(table, sql)

    def test_navigation_keeps_storage_and_organization_tools(self):
        org = reverse('organization_home', args=[self.org.slug])
        for user in (None, self.member, self.org_admin, self.admin):
            with self.subTest(user=user):
                client = Client()
                if user:
                    client.force_login(user)
                status = client.get(reverse('status_all'))
                self.assertContains(status, 'href="%s"' % reverse('runtime_list'))
                self.assertNotContains(status, '/status/oj/')
                self.assertNotContains(status, '/status/judging-usage/')
                self.assertNotContains(status, '/status/test-data/')
                self.assertNotContains(status, '/status/storage/orgs/')
                for name in ('admin_tools', 'status_storage'):
                    self.assertContains(status, 'href="%s"' % reverse(name), count=int(user == self.admin))
                if user != self.admin:
                    self.assertEqual(client.get(reverse('status_storage')).status_code, 404)

                home = client.get(org)
                self.assertContains(home, 'href="%s"' % reverse('problem_list_organization', args=[self.org.slug]))
                for suffix in ('/judging-usage/', '/test-data/', '/storage/'):
                    self.assertNotContains(home, org + suffix)

    def test_contest_statistics_still_render(self):
        contest = create_contest('stats', is_visible=True)
        self.client.force_login(self.admin)
        page = self.client.get(reverse('contest_stats', args=[contest.key]))
        for chart in ('problem-status-count', 'problem-ac-rate', 'language-count', 'language-ac-rate'):
            self.assertContains(page, 'id="%s"' % chart)
