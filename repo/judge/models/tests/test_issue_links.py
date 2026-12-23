from unittest.mock import patch
from urllib.parse import parse_qs, quote, urlsplit

import pyotp
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from lxml.html import fromstring

from judge.models import GeneralIssue, Ticket
from judge.models.tests.util import create_problem, create_user
from judge.utils.tickets import ISSUE_URL_LIMIT, report_issue_url


def param(url, key):
    return parse_qs(urlsplit(url).query)[key][0]


def ticket_url(page):
    return reverse('new_issue_ticket') + '?issue_url=' + quote(page)


def login_url(path):
    return reverse('auth_login') + '?next=' + quote(path)


def login_targets(doc):
    # The language switcher also has a field called next.
    return doc.xpath('//form[.//input[@name="password"]]//input[@name="next"]/@value')


class ReportLinkTests(SimpleTestCase):
    def link(self, path):
        return report_issue_url(RequestFactory().get(path, secure=True))

    def test_private_and_recursive_pages(self):
        for path in ('/accounts/login/', '/accounts/2fa/', '/accounts/activate/sample/',
                     '/accounts/password/reset/confirm/sample/', '/accounts/password/change/',
                     '/login/google-oauth2/', '/complete/facebook/', '/disconnect/github-secure/',
                     '/tickets/new', '/problem/sample/tickets/new', '/public-ranking/sample'):
            with self.subTest(path=path):
                self.assertIsNone(self.link(path))

    def test_only_display_filters_are_included(self):
        url = self.link('/problems/?page=2&token=abc&next=/accounts/login/&type=a&type=b&access_code=x&code=y')
        self.assertEqual(param(url, 'issue_url'), 'https://testserver/problems/?page=2&type=a&type=b')
        self.assertEqual(param(self.link('/'), 'issue_url'), 'https://testserver/')

    def test_prefill_falls_back_to_path_then_blank(self):
        page = 'https://testserver/problems/'
        query = '?search=' + 'x' * (ISSUE_URL_LIMIT - len(page) - len('?search='))
        self.assertEqual(param(self.link('/problems/' + query), 'issue_url'), page + query)
        self.assertEqual(param(self.link('/problems/' + query + 'x'), 'issue_url'), page)
        self.assertEqual(self.link('/' + 'x' * ISSUE_URL_LIMIT), reverse('new_issue_ticket'))


@override_settings(ALLOWED_HOSTS=['oj.clue.edu.vn'], VNOJ_IGNORED_ORGANIZATION_SUBDOMAINS=['oj'])
class TicketFlowTests(TestCase):
    origin = 'https://oj.clue.edu.vn'
    page = '/user/sample/streaks/?day=2026-10-30&year=2026'

    @classmethod
    def setUpTestData(cls):
        cls.user = create_user('reporter')
        cls.user.set_password('example-test-password')
        cls.user.save(update_fields=['password'])

    def setUp(self):
        self.client.defaults['HTTP_HOST'] = 'oj.clue.edu.vn'

    def get(self, url):
        return self.client.get(url, secure=True)

    def login(self, path):
        with patch('judge.views.user.PwnedPasswordsValidator.validate'):
            response = self.client.post(login_url(path), {
                'username': self.user.username, 'password': 'example-test-password', 'next': path,
            }, secure=True)
        self.assertEqual(response.status_code, 302)
        return response['Location']

    def test_direct_login_preserves_return_query_and_host_validation(self):
        self.assertEqual(self.login(self.page), self.page)
        self.client.logout()
        self.assertNotIn('other.example', self.login('https://other.example/tickets/new'))

    def test_failed_login_keeps_return_path_without_a_report_link(self):
        ticket = ticket_url(self.origin + self.page)
        response = self.client.post(login_url(ticket), {
            'username': self.user.username, 'password': '', 'next': ticket,
        }, secure=True)
        self.assertNotContains(response, 'fa-exclamation-triangle')
        self.assertEqual(login_targets(fromstring(response.content)), [ticket])

    @patch('judge.forms.CustomAuthenticationForm._has_social_auth', return_value=True)
    def test_social_links_preserve_next_as_one_value(self, auth):
        for target in (self.page, ticket_url(self.origin + self.page), reverse('new_problem_ticket', args=['sample'])):
            with self.subTest(target=target):
                response = self.get(login_url(target))
                self.assertNotContains(response, 'fa-exclamation-triangle')
                doc = fromstring(response.content)
                self.assertEqual(login_targets(doc), [target])
                links = doc.xpath('//a[starts-with(@class,"social ")]/@href')
                self.assertEqual(len(links), 3)
                for link in links:
                    self.assertEqual(parse_qs(urlsplit(link).query), {'next': [target]})

    @patch('judge.views.ticket.on_new_ticket.delay')
    def test_general_issue_round_trip(self, enqueue):
        page = self.get('/?page=2&code=private&year=2026')
        link, = fromstring(page.content).xpath('//a[.//i[contains(@class,"fa-exclamation-triangle")]]/@href')
        source = self.origin + '/?page=2&year=2026'
        self.assertEqual(link, ticket_url(source))
        login = self.get(link)
        self.assertEqual(login.status_code, 302)
        self.assertEqual(param(login['Location'], 'next'), link)
        self.assertEqual(self.login(link), link)
        form = self.get(link)
        self.assertNotContains(form, 'fa-exclamation-triangle')
        self.assertEqual(fromstring(form.content).xpath('//input[@name="issue_url"]/@value'), [source])
        saved = self.client.post(link, {'title': 'Issue', 'issue_url': source, 'body': 'Details'}, secure=True)
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(GeneralIssue.objects.get().issue_url, source)
        enqueue.assert_called_once()

    def test_old_links_stop_before_adding_another_login_layer(self):
        ticket = ticket_url(self.origin + self.page)
        blank = reverse('new_issue_ticket')
        for depth in range(2, 7):
            ticket = ticket_url(self.origin + login_url(ticket))
            with self.subTest(depth=depth):
                response = self.get(ticket)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response['Location'], blank)
                self.assertIn('no-store', response['Cache-Control'])
                self.assertEqual(response['Referrer-Policy'], 'no-referrer')
                login = self.get(login_url(ticket))
                self.assertNotContains(login, 'fa-exclamation-triangle')
                self.assertEqual(login_targets(fromstring(login.content)), [blank])
        self.assertEqual(self.client.head(ticket, secure=True)['Location'], blank)
        self.assertEqual(param(self.get(blank)['Location'], 'next'), blank)
        self.client.force_login(self.user)
        self.assertEqual(self.get(ticket)['Location'], blank)
        self.assertContains(self.get(blank), 'name="issue_url"')

    def test_legacy_prefill_is_local_bounded_and_does_not_affect_post(self):
        for value in ('https://other.example/', self.origin + '/accounts/activate/secret/',
                      self.origin + '/tickets/new', self.origin + '/' + 'x' * ISSUE_URL_LIMIT):
            self.assertEqual(self.get(ticket_url(value))['Location'], reverse('new_issue_ticket'))
        old = ticket_url(self.origin + '/problems/?page=1&access_code=x')
        self.assertEqual(self.get(old)['Location'], ticket_url(self.origin + '/problems/?page=1'))
        self.client.force_login(self.user)
        invalid = self.client.post(old, {'title': 'Issue', 'body': 'Details'}, secure=True)
        self.assertContains(invalid, 'name="issue_url"')
        self.assertFalse(GeneralIssue.objects.exists())

    def test_relative_prefill_is_normalized_once(self):
        link = ticket_url('/problems/?type=math&search=a%2Bb%20c&token=x#fragment')
        canonical = ticket_url(self.origin + '/problems/?type=math&search=a%2Bb+c')
        self.assertEqual(self.get(link)['Location'], canonical)
        self.assertEqual(param(self.get(canonical)['Location'], 'next'), canonical)
        self.client.force_login(self.user)
        self.assertContains(self.get(canonical), 'name="issue_url"')

    def test_two_factor_keeps_ticket_target(self):
        profile = self.user.profile
        profile.is_totp_enabled = True
        profile.totp_key = pyotp.random_base32()
        profile.save(update_fields=['is_totp_enabled', 'totp_key'])
        ticket = ticket_url(self.origin + self.page)
        self.assertEqual(self.login(ticket), ticket)
        challenge = self.get(ticket)['Location']
        self.assertEqual(urlsplit(challenge).path, reverse('login_2fa'))
        self.assertEqual(param(challenge, 'next'), ticket)
        self.assertNotContains(self.get(challenge), 'fa-exclamation-triangle')
        code = pyotp.TOTP(profile.totp_key).now()
        redirect = self.client.post(challenge, {'totp_or_scratch_code': code}, secure=True)
        self.assertEqual(redirect['Location'], ticket)
        self.assertContains(self.get(ticket), 'name="issue_url"')

    @patch('judge.views.ticket.on_new_ticket.delay')
    def test_problem_ticket_keeps_problem_and_assignee(self, enqueue):
        author = create_user('author')
        problem = create_problem('sample', authors=[author.username], is_public=True)
        link = reverse('new_problem_ticket', args=[problem.code])
        detail = self.get(reverse('problem_detail', args=[problem.code]))
        links = fromstring(detail.content).xpath('//a[.//i[contains(@class,"fa-exclamation-triangle")]]/@href')
        self.assertIn(link, links)
        self.assertEqual(param(self.get(link)['Location'], 'next'), link)
        self.assertEqual(self.login(link), link)
        self.assertNotContains(self.get(link), 'fa-exclamation-triangle')
        response = self.client.post(link, {'title': 'Question', 'body': 'Details'}, secure=True)
        self.assertEqual(response.status_code, 302)
        ticket = Ticket.objects.get()
        self.assertEqual(ticket.linked_item, problem)
        self.assertEqual(list(ticket.assignees.all()), [author.profile])
        enqueue.assert_called_once()
