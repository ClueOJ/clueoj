"""Compare the warm-cache middleware against the complete Django calendar stack."""
from datetime import date, datetime, timezone
from unittest.mock import patch
from urllib.parse import quote

from django.conf import settings
from django.core.exceptions import MiddlewareNotUsed
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import translation

from judge.middleware import FinalNotFoundResponse
from judge.models import ExamTag, StreakEpoch
from judge.models.tests.util import CommonDataMixin, create_problem
from judge.streak_calendar import StreakCalendarMiddleware, _calendar_cache
from judge.utils.exam_offline import start_attempt
from judge.utils.streaks import streak_day
from judge.views.streaks import UserStreakPage


OJ = 'oj.clue.edu.vn'
ALIAS = 'oj.clue.id.vn'
ORG = 'hpc.clue.edu.vn'
FIRST = date(2026, 10, 30)
LIMITS = {OJ: FIRST.isoformat(), ALIAS: FIRST.isoformat()}
BASE = '/user/normal/streaks'
OLD = '?day=2026-10-29&year=2026'
PRIOR = '?year=2000&day=2000-02-29'
START = '?year=2026&day=2026-10-30'


def request(client, url, method='GET', secure=True, **meta):
    meta.setdefault('HTTP_HOST', OJ)
    meta.setdefault('REQUEST_URI', url)
    return getattr(client, method.lower())(url, secure=secure, **meta)


def contract(response):
    keys = ('Location', 'Content-Type', 'Content-Language', 'Vary', 'X-Frame-Options', 'Cache-Control')
    values = [response.status_code, *(response.get(key) for key in keys), bool(response.cookies)]
    if response.get('Content-Type', '').startswith('text/plain'):
        values.extend((response.get('Content-Length'), response.content))
    return values


@override_settings(STREAKS_ENABLED=True, APPEND_SLASH=True, PREPEND_WWW=False, LANGUAGE_CODE='vi',
                   STREAK_CALENDAR_EARLY_404=LIMITS, ALLOWED_HOSTS=[OJ, ALIAS, ORG, 'testserver'],
                   VNOJ_IGNORED_ORGANIZATION_SUBDOMAINS=['oj', 'testserver'])
class CalendarEdgeTests(CommonDataMixin, TestCase):
    def setUp(self):
        _calendar_cache.clear()
        self.addCleanup(_calendar_cache.clear)
        self.user = self.users['normal']
        self.assertEqual(reverse('user_streaks', args=[self.user.username]), BASE + '/')
        self.epoch = StreakEpoch.objects.create(pk=1, submission_id=0,
                                                started_at=datetime(2026, 10, 29, 17, tzinfo=timezone.utc))
        # Keep the view and middleware on the same day regardless of the test machine's clock.
        for clock in ('judge.streak_calendar.streak_day', 'judge.views.streaks.streak_day'):
            mock = patch(clock, side_effect=lambda when=None: streak_day(when) if when else date(2026, 12, 31))
            mock.start()
            self.addCleanup(mock.stop)

    def compare(self, url, **meta):
        with self.settings(STREAK_CALENDAR_EARLY_404={}):
            reference = request(Client(), url, **meta)
        with patch('judge.streak_calendar._early_response') as early:
            actual = request(Client(), url, **meta)
            early.assert_not_called()
        self.assertEqual(contract(actual), contract(reference))
        if actual.context is not None and 'selected_day' in actual.context:
            self.assertEqual(actual.context['selected_day'], reference.context['selected_day'])
        return actual

    def test_order_and_disabled_settings(self):
        chain = settings.MIDDLEWARE
        position = chain.index('judge.streak_calendar.StreakCalendarMiddleware')
        self.assertEqual(chain[position - 1], 'judge.middleware.ShortCircuitMiddleware')
        self.assertEqual(chain[position + 1], 'django.middleware.common.CommonMiddleware')
        for flags in ({'STREAK_CALENDAR_EARLY_404': {}}, {'STREAK_CALENDAR_EARLY_404': True},
                      {'STREAK_CALENDAR_EARLY_404': {ORG: FIRST.isoformat()}},
                      {'STREAK_CALENDAR_EARLY_404': {OJ: '2026-02-29'}},
                      {'APPEND_SLASH': False}, {'PREPEND_WWW': True}, {'STREAKS_ENABLED': False},
                      {'DISALLOWED_USER_AGENTS': ['test']}, {'VNOJ_IGNORED_ORGANIZATION_SUBDOMAINS': []}):
            with self.settings(**flags), self.assertRaises(MiddlewareNotUsed):
                StreakCalendarMiddleware(None)

    def test_cold_cache_never_loads_epoch_and_view_warms_it(self):
        with self.assertNumQueries(0):
            response = request(self.client, BASE + OLD)
        self.assertEqual((response.status_code, response['Location']), (301, BASE + '/' + OLD))
        self.assertIsNone(_calendar_cache.get('first_day'))
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(request(self.client, BASE + '/' + OLD).status_code, 404)
        self.assertEqual(sum('judge_streakepoch' in q['sql'] for q in queries), 1)
        self.assertEqual(_calendar_cache.get('first_day'), FIRST)
        with self.assertNumQueries(0), patch.object(UserStreakPage, 'dispatch') as view:
            for slash in ('', '/'):
                self.assertIsInstance(request(self.client, BASE + slash + OLD), FinalNotFoundResponse)
            view.assert_not_called()

    def test_rollout_host_and_year_limits(self):
        _calendar_cache.set('first_day', FIRST)
        with self.settings(STREAK_CALENDAR_EARLY_404={OJ: '2026-01-01'}):
            client = Client()
            self.assertEqual(request(client, BASE + PRIOR).status_code, 404)
            self.assertEqual(request(client, BASE + OLD).status_code, 301)
            self.assertEqual(request(client, BASE + PRIOR, HTTP_HOST=ALIAS).status_code, 301)
        for incorrect in ('2026-10-31', '2026-10-29', '2025-01-01'):
            with self.settings(STREAK_CALENDAR_EARLY_404={OJ: incorrect}):
                self.assertEqual(request(Client(), BASE + PRIOR).status_code, 301)

    def test_warm_language_headers_and_both_slash_forms(self):
        _calendar_cache.set('first_day', FIRST)
        for host in (OJ, ALIAS):
            for method in ('GET', 'HEAD'):
                for lang in (None, 'vi', 'en', 'vi-VN', 'en-US', 'en-GB', 'en-US,en;q=0.9,vi;q=0.6',
                             'vi-VN,vi;q=0.9,en;q=0.7', 'fr,*;q=0.5', 'en;q=0.2,vi;q=0.8', '*',
                             'zh-CN,fr;q=0.8', 'en;q=wrong'):
                    meta = {'HTTP_HOST': host}
                    if lang is not None:
                        meta['HTTP_ACCEPT_LANGUAGE'] = lang
                    for query in (OLD, PRIOR):
                        with self.settings(STREAK_CALENDAR_EARLY_404={}):
                            original = Client()
                            redirect = request(original, BASE + query, method, **meta)
                            self.assertEqual((redirect.status_code, redirect['Location']), (301, BASE + '/' + query))
                            reference = request(original, redirect['Location'], method, **meta)
                        self.assertIsInstance(reference, FinalNotFoundResponse)
                        for slash in ('', '/'):
                            previous = translation.get_language()
                            actual = request(self.client, BASE + slash + query, method, **meta)
                            self.assertEqual(translation.get_language(), previous)
                            self.assertEqual(contract(actual), contract(reference))
                            self.assertEqual(actual['Content-Type'], 'text/plain; charset=utf-8')
                            self.assertEqual(actual['Vary'], 'Accept-Language, Cookie')
                            self.assertIn('private', actual['Cache-Control'])
                            self.assertIn('no-store', actual['Cache-Control'])
                            self.assertEqual(actual['X-Frame-Options'], 'DENY')
                            self.assertFalse(actual.cookies)
                            if method == 'HEAD':
                                self.assertFalse(actual.content)

    def test_ambiguous_queries_dates_and_paths_fall_through(self):
        _calendar_cache.set('first_day', FIRST)
        for query in ('?year=2025', '?day=2026-10-29', START, '?day=2026-10-31&year=2026',
                      '?day=1970-10-29&year=1970', '?year=2025&day=2025-02-29',
                      '?day=2026-04-31&year=2026', '?day=2025-01-01&year=2026',
                      '?day=2026-10-29&Year=2026', '?d%61y=2026-10-29&year=2026',
                      '?year=2027&day=2026-10-29', '?year=2027&day=2027-01-01',
                      OLD + '&view=month', PRIOR + '&month=2', OLD + '&day=2026-10-30', OLD + '&year=2026', OLD + '&'):
            for slash in ('', '/'):
                self.compare(BASE + slash + query)
        for extra in ({'HTTP_COOKIE': 'sessionid=synthetic'}, {'HTTP_COOKIE': 'django_language=en'},
                      {'HTTP_AUTHORIZATION': 'Bearer bad'}, {'HTTP_AUTHORIZATION': 'Bearer ' + 'A' * 48},
                      {'HTTP_HOST': ORG}, {'REQUEST_URI': ''}, {'REQUEST_URI': '/user/%6eormal/streaks' + OLD},
                      {'REQUEST_URI': '/user/normal//streaks' + OLD}, {'secure': False},
                      {'method': 'POST'}, {'method': 'OPTIONS'}):
            for slash in ('', '/'):
                self.compare(BASE + slash + OLD, **extra)
        self.assertEqual(self.client.get(BASE + OLD, secure=True, HTTP_HOST=OJ).status_code, 301)
        for path in ('/accounts/login/', '/tickets/new', '/user/normal', '/user/nonexistent/streaks/' + START):
            self.compare(path)
        self.assertEqual(self.compare(BASE + '/' + START).context['selected_day'], FIRST)

    def test_vietnam_new_year_requires_explicit_year(self):
        _calendar_cache.set('first_day', FIRST)
        for hour, expected in ((16, 404), (17, 200)):
            today = streak_day(datetime(2026, 12, 31, hour, tzinfo=timezone.utc))
            with patch.object(UserStreakPage, 'calendar_today', today), \
                    patch('judge.streak_calendar.streak_day', return_value=today):
                self.assertEqual(request(self.client, BASE + OLD).status_code, 404)
                self.assertEqual(self.compare(BASE + '/?day=2026-10-29').status_code, expected)

    def test_missing_changed_or_disabled_epoch(self):
        self.epoch.started_at = datetime(2026, 10, 29, 16, 59, tzinfo=timezone.utc)
        self.epoch.save(update_fields=['started_at'])
        self.assertEqual(request(self.client, BASE + '/' + OLD).status_code, 200)
        self.assertEqual(request(self.client, BASE + OLD).status_code, 301)
        self.assertEqual(request(self.client, BASE + PRIOR).status_code, 301)
        with self.settings(STREAKS_ENABLED=False):
            self.assertEqual(request(self.client, BASE + PRIOR).status_code, 301)
            self.assertNotIsInstance(request(self.client, BASE + '/' + PRIOR), FinalNotFoundResponse)
        self.epoch.delete()
        _calendar_cache.clear()
        self.assertEqual(request(self.client, BASE + '/' + PRIOR).status_code, 200)
        self.assertEqual(request(self.client, BASE + PRIOR).status_code, 301)

    def test_session_api_two_factor_and_exam(self):
        _calendar_cache.set('first_day', FIRST)
        header = 'Bearer ' + self.user.profile.generate_api_token()
        urls = (BASE + OLD, BASE + '/' + OLD, BASE + '/' + START)
        for url in urls:
            self.compare(url, HTTP_AUTHORIZATION=header)
        self.client.force_login(self.user)
        for stage, statuses in (('session', (301, 404, 200)), ('two_factor', (301, 302, 302)),
                                ('offline', (301, 403, 403))):
            self.user.profile.is_totp_enabled = stage == 'two_factor'
            self.user.profile.save(update_fields=['is_totp_enabled'])
            if stage == 'offline':
                exam = ExamTag.objects.create(slug='edge-exam', name='Offline', duration_minutes=60,
                                              virtual_offline_enabled=True, day_count=1)
                create_problem(code='edgeproblem', is_public=True).exam_tags.add(exam)
                start_attempt(self.user.profile.pk, exam.pk)
            for url, status in zip(urls, statuses):
                result = request(self.client, url)
                self.assertEqual(result.status_code, status)
                if status == 302:
                    self.assertEqual(result['Location'], reverse('login_2fa') + '?next=' + quote(url))
        self.user.profile.is_unlisted = True
        self.user.profile.save(update_fields=['is_unlisted'])
        self.assertEqual(self.compare(BASE + '/' + START).status_code, 404)
        for name in ('normal', 'missing_calendar_user'):
            before = request(Client(), '/user/' + name + '/streaks' + OLD, HTTP_ACCEPT_LANGUAGE='en')
            self.assertEqual((before.status_code, before.content), (404, b'No streak data yet'))

    def test_diagnostics_have_no_request_fields(self):
        with self.assertLogs('judge.streak_calendar', 'INFO') as captured:
            request(self.client, BASE + PRIOR)
            _calendar_cache.set('first_day', FIRST)
            request(self.client, BASE + '/' + OLD)
            request(self.client, BASE + PRIOR, HTTP_COOKIE='cookie=synthetic')
        self.assertEqual([record.getMessage() for record in captured.records],
                         ['streak_calendar oj cold prior bare', 'streak_calendar oj warm cutoff slash'])
