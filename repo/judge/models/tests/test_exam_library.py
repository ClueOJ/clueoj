from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.html import escape
from lxml import html

from judge.models import ExamCategory, ExamTag, ExamTagProblemPoint, ExamUserProgress, Profile, SiteContentSettings
from judge.models.tests.util import create_contest, create_contest_participation, create_contest_problem, create_problem, \
    create_user
from judge.utils.exam_offline import start_attempt
from judge.utils.exams import build_exam_snapshots, exam_detail_path
from judge.views.exams import ExamsListView


class ExamLibraryTests(TestCase):
    list_path = '/exams-list/'
    legacy_query = 'compare_milestones=0&keyword=&exam_category=HSG+THCS&province=&host_location=&year='

    def setUp(self):
        snapshot_dir = TemporaryDirectory()
        self.addCleanup(snapshot_dir.cleanup)
        settings = override_settings(CLUE_EXAMS_SNAPSHOT_ROOT=snapshot_dir.name)
        settings.enable()
        self.addCleanup(settings.disable)
        rebuild = patch('judge.signals.queue_exams_snapshot_rebuild')
        rebuild.start()
        self.addCleanup(rebuild.stop)
        school, _ = ExamCategory.objects.get_or_create(name='HSG THCS')
        ExamCategory.objects.get_or_create(name='Empty category')
        ExamTag.objects.create(slug='test-2025', name='Test 2025', category=school, year=2025,
                               exam_date='2025-01-01')
        ExamTag.objects.create(slug='test-2026', name='Test 2026', category=school, year=2026,
                               exam_date='2026-01-01')
        ExamTag.objects.create(slug='test-no-year', name='Test with no year', category=school, exam_date='2024-01-01')
        ExamTag.objects.create(slug='test-private', name='Private test', category=school, year=2010, is_public=False)
        ExamTag.objects.create(slug='test-uncategorized', name='Uncategorized test', exam_date='2024-01-01')
        build_exam_snapshots()

    def test_home_shows_cards_counted_from_public_exams(self):
        response = self.client.get(self.list_path)
        self.assertContains(response, 'class="exam-category-grid"')
        self.assertNotContains(response, 'class="table striped exam-list-table"')
        self.assertEqual(response.context['category_cards'], [{
            'name': 'HSG THCS', 'href': '/exams-list/?exam_category=HSG+THCS', 'selected': False,
            'count': 3, 'first_year': 2025, 'last_year': 2026,
        }])

    def test_undated_public_exam_is_accessible_only_by_direct_url(self):
        category = ExamCategory.objects.get(name='HSG THCS')
        exam = ExamTag.objects.create(slug='archive-example', name='Archived exam', category=category, year=2024,
                                      expected_count=1)
        problem = create_problem(code='archive_example_problem', is_public=True)
        ExamTagProblemPoint.objects.create(exam_tag=exam, problem=problem, points=10)
        build_exam_snapshots()

        home = self.client.get(self.list_path)
        self.assertEqual(home.context['category_cards'][0]['count'], 3)
        listing = self.client.get(self.list_path, {'keyword': 'Archived exam'})
        self.assertEqual(listing.context['result_count'], 0)
        self.assertEqual(listing.context['summary']['total'], 4)
        self.assertNotContains(self.client.get(self.list_path, {'view': 'list'}), '/exams/archive-example/')
        api_list = self.client.get(reverse('api_exams_list')).json()
        self.assertNotIn(exam.slug, [item['slug'] for item in api_list['items']])
        self.assertEqual(api_list['summary'], {'total': 4, 'complete': 0, 'updating': 0, 'missing': 4})

        detail_path = reverse('exam_detail', args=[exam.slug])
        Path(exam_detail_path(exam.slug)).unlink()
        detail_page = self.client.get(detail_path)
        self.assertContains(detail_page, 'Archived exam')
        self.assertContains(detail_page, reverse('problem_detail', args=[problem.code]))
        detail_api = self.client.get(reverse('api_exam_detail', args=[exam.slug]))
        self.assertEqual([row['code'] for row in detail_api.json()['problems']], [problem.code])
        self.assertEqual(self.client.get(reverse('exam_detail', args=['test-private'])).status_code, 404)

        exam.exam_date = '2024-02-01'
        exam.save(update_fields=['exam_date'])
        build_exam_snapshots()
        self.assertContains(self.client.get(self.list_path, {'keyword': 'Archived exam'}), detail_path)

    def test_exam_navigation_lists_each_exam_with_its_own_problems(self):
        exam = ExamTag.objects.get(slug='test-2026')
        exam.day_count = 2
        exam.save(update_fields=['day_count'])
        other_exam = ExamTag.objects.get(slug='test-2025')
        first = create_problem(code='exam_nav_z_first', is_public=True)
        second = create_problem(code='exam_nav_a_second', is_public=True)
        other_first = create_problem(code='exam_nav_other_first', is_public=True)
        hidden = create_problem(code='exam_nav_hidden', is_public=False)
        org_only = create_problem(code='exam_nav_org', is_public=True, is_organization_private=True)
        ExamTagProblemPoint.objects.create(exam_tag=exam, problem=first, day_number=1, sort_order=1, points=7)
        ExamTagProblemPoint.objects.create(exam_tag=exam, problem=second, day_number=2, sort_order=2, points=6)
        ExamTagProblemPoint.objects.create(exam_tag=exam, problem=hidden, sort_order=0)
        ExamTagProblemPoint.objects.create(exam_tag=exam, problem=org_only, sort_order=0)
        ExamTagProblemPoint.objects.create(exam_tag=other_exam, problem=other_first, sort_order=1, points=5)
        ExamTagProblemPoint.objects.create(exam_tag=other_exam, problem=first, sort_order=2, points=10)
        build_exam_snapshots()

        exam_url = reverse('exam_detail', args=[exam.slug])
        other_exam_url = reverse('exam_detail', args=[other_exam.slug])
        first_url = reverse('problem_detail', args=[first.code])
        second_url = reverse('problem_detail', args=[second.code])
        other_first_url = reverse('problem_detail', args=[other_first.code])
        self.assertContains(self.client.get(exam_url), f'href="{first_url}"')
        first_page = self.client.get(first_url)
        self.assertEqual(first_page.status_code, 200)
        nav = html.fromstring(first_page.content).xpath('//*[@aria-labelledby="exam-navigation-title"]')[0]
        self.assertEqual(nav.xpath('./section/h4/a/@href'), [exam_url, other_exam_url])
        self.assertEqual([group.xpath('.//ol//a/@href') for group in nav.xpath('./section')], [
            [first_url, second_url], [other_first_url, first_url],
        ])
        current = nav.xpath('.//ol//a[@aria-current="page"]')
        self.assertEqual([(link.get('href'), link.text) for link in current], [(first_url, '1'), (first_url, '2')])
        self.assertEqual([day for day, _ in first_page.context['exam_navigation'][0]['days']], [1, 2])

        second_page = self.client.get(second_url)
        nav = html.fromstring(second_page.content).xpath('//*[@aria-labelledby="exam-navigation-title"]')[0]
        self.assertEqual(nav.xpath('./section/h4/a/@href'), [exam_url])
        self.assertEqual(nav.xpath('.//ol//a[@aria-current="page"]/@href'), [second_url])

    def test_exam_navigation_displays_at_most_three_public_dated_exams(self):
        problem = create_problem(code='exam_nav_shared', is_public=True)
        archived = ExamTag.objects.create(slug='archived-navigation', name='Archived navigation')
        private = ExamTag.objects.get(slug='test-private')
        ExamTag.objects.filter(pk=private.pk).update(exam_date='2030-01-01')
        public_slugs = ['test-2026', 'test-2025', 'test-no-year', 'test-uncategorized']
        for exam in [archived, private, *ExamTag.objects.filter(slug__in=public_slugs)]:
            ExamTagProblemPoint.objects.create(exam_tag=exam, problem=problem)
        build_exam_snapshots()

        problem_url = reverse('problem_detail', args=[problem.code])
        archived_url = reverse('exam_detail', args=[archived.slug])
        self.assertContains(self.client.get(archived_url), f'href="{problem_url}"')
        exam_urls = [reverse('exam_detail', args=[slug]) for slug in public_slugs]
        for query in ({}, {'exam': 'test-uncategorized'}):
            with self.subTest(query=query):
                page = self.client.get(problem_url, query)
                nav = html.fromstring(page.content).xpath('//*[@aria-labelledby="exam-navigation-title"]')[0]
                self.assertEqual(nav.xpath('./section/h4/a/@href'), exam_urls[:3])
                self.assertEqual(nav.xpath('.//ol//a/@href'), [problem_url] * 3)

        ExamTag.objects.filter(slug='test-2025').update(exam_date=None)
        self.assertEqual([exam['url'] for exam in self.client.get(problem_url).context['exam_navigation']],
                         [exam_urls[0], *exam_urls[2:]])
        ExamTag.objects.filter(slug__in=public_slugs).update(exam_date=None)
        self.assertNotContains(self.client.get(problem_url), 'id="exam-navigation-title"')

    def test_exam_navigation_is_hidden_during_a_contest_or_offline_attempt(self):
        exam = ExamTag.objects.get(slug='test-2026')
        exam.virtual_offline_enabled = True
        exam.duration_minutes = 30
        exam.save(update_fields=['virtual_offline_enabled', 'duration_minutes'])
        problem = create_problem(code='exam_nav_during_exam', is_public=True)
        ExamTagProblemPoint.objects.create(exam_tag=exam, problem=problem, points=10)
        user = create_user('exam-navigation-user')
        self.client.force_login(user)
        problem_url = reverse('problem_detail', args=[problem.code])
        self.assertContains(self.client.get(problem_url), 'id="exam-navigation-title"')

        contest = create_contest(key='exam-navigation-contest', is_visible=True)
        create_contest_problem(contest=contest, problem=problem)
        participation = create_contest_participation(contest=contest, user=user.profile)
        Profile.objects.filter(pk=user.profile.pk).update(current_contest=participation)
        self.assertNotContains(self.client.get(problem_url), 'id="exam-navigation-title"')

        Profile.objects.filter(pk=user.profile.pk).update(current_contest=None)
        start_attempt(user.profile.pk, exam.pk)
        self.assertNotContains(self.client.get(problem_url), 'id="exam-navigation-title"')

    def test_site_content_changes_are_visible_on_the_homepage_and_both_exam_library_views(self):
        original_url = SiteContentSettings.objects.get().exam_contribution_url
        self.assertContains(self.client.get(self.list_path), f'href="{original_url}"')
        homepage = self.client.get(reverse('home'))
        self.assertContains(homepage, 'Chào mừng các bạn đến với ClueOJ!')
        welcome_links = html.fromstring(homepage.content).xpath(
            '//section[@aria-labelledby="home-welcome-title"]//a/@href',
        )
        self.assertEqual(welcome_links, ['/problem/contest06_aa', '/shop/', '/exams-list/'])

        superuser = create_user('exam-contribution-admin', is_staff=True, is_superuser=True)
        self.client.force_login(superuser)
        changelist = reverse('admin:judge_sitecontentsettings_changelist')
        change_page = reverse('admin:judge_sitecontentsettings_change', args=[1])
        self.assertContains(self.client.get(reverse('admin:index')), changelist)
        self.assertRedirects(self.client.get(changelist), change_page)
        self.assertContains(self.client.get(change_page), 'data-markdownfy-url="/widgets/preview/default"')

        form_data = {
            'welcome_enabled': 'on',
            'welcome_title': '👋 Chào mừng <ClueOJ>',
            'welcome_body': '**Welcome!** [Exam library](/exams-list/)\n\n<em>Raw HTML</em>',
            'exam_contribution_url': 'https://forms.gle/updated-form',
            'problem_pins-TOTAL_FORMS': 0,
            'problem_pins-INITIAL_FORMS': 0,
        }
        preview = self.client.post(reverse('default_preview'), {'content': form_data['welcome_body']})
        self.assertContains(preview, '<strong>Welcome!</strong>')
        self.assertContains(preview, '&lt;em&gt;Raw HTML&lt;/em&gt;')

        for invalid_url in ('javascript:alert(1)', 'http://example.org/contribute'):
            with self.subTest(url=invalid_url):
                response = self.client.post(change_page, {**form_data, 'exam_contribution_url': invalid_url})
                self.assertTrue(response.context['adminform'].form.errors['exam_contribution_url'])
                self.assertEqual(SiteContentSettings.objects.get().exam_contribution_url, original_url)

        self.assertRedirects(self.client.post(change_page, {**form_data, '_save': 'Save'}), changelist,
                             target_status_code=302)
        self.client.logout()
        homepage = self.client.get(reverse('home'))
        self.assertContains(homepage, '👋 Chào mừng &lt;ClueOJ&gt;')
        self.assertContains(homepage, preview.content.decode().strip())
        for path in (self.list_path, self.list_path + '?view=list'):
            with self.subTest(path=path):
                self.assertContains(self.client.get(path), 'href="https://forms.gle/updated-form" '
                                    'class="button exam-contribution-link"')

    def test_superuser_can_hide_and_restore_the_welcome_box(self):
        settings = SiteContentSettings.objects.get()
        home = reverse('home')
        change_page = reverse('admin:judge_sitecontentsettings_change', args=[settings.pk])
        self.client.force_login(create_user('welcome-box-admin', is_staff=True, is_superuser=True))
        self.assertContains(self.client.get(change_page), 'name="welcome_enabled"')
        self.assertContains(self.client.get(home), 'id="home-welcome-title"')

        form_data = {
            'welcome_title': settings.welcome_title,
            'welcome_body': settings.welcome_body,
            'exam_contribution_url': settings.exam_contribution_url,
            'problem_pins-TOTAL_FORMS': 0,
            'problem_pins-INITIAL_FORMS': 0,
            '_save': 'Save',
        }
        self.assertEqual(self.client.post(change_page, form_data).status_code, 302)
        self.assertNotContains(self.client.get(home), 'class="home-welcome"')
        self.assertContains(self.client.get(self.list_path), f'href="{settings.exam_contribution_url}"')
        settings.refresh_from_db()
        self.assertFalse(settings.welcome_enabled)
        self.assertEqual(settings.welcome_title, form_data['welcome_title'])
        self.assertEqual(settings.welcome_body, form_data['welcome_body'])

        self.assertEqual(self.client.post(change_page, {**form_data, 'welcome_enabled': 'on'}).status_code, 302)
        self.assertContains(self.client.get(home), settings.welcome_title)

    def test_staff_cannot_edit_site_content_even_with_model_permissions(self):
        staff = create_user('exam-contribution-staff', is_staff=True, user_permissions=(
            'view_sitecontentsettings', 'change_sitecontentsettings',
        ))
        self.client.force_login(staff)
        changelist = reverse('admin:judge_sitecontentsettings_changelist')
        change_page = reverse('admin:judge_sitecontentsettings_change', args=[1])
        self.assertNotContains(self.client.get(reverse('admin:index')), changelist)
        self.assertEqual(self.client.get(changelist).status_code, 403)
        self.assertEqual(self.client.get(change_page).status_code, 403)
        self.assertEqual(self.client.post(change_page, {
            'welcome_title': 'Unauthorized change',
            'welcome_body': 'Unauthorized change',
            'exam_contribution_url': 'https://forms.gle/unauthorized',
        }).status_code, 403)

    def test_long_query_and_legacy_category_alias_open_collapsed_results(self):
        for query in (self.legacy_query, 'exam_category=&exam_type=HSG+THCS'):
            with self.subTest(query=query):
                response = self.client.get(f'{self.list_path}?{query}')
                self.assertContains(response, '<details class="exam-category-picker">')
                self.assertContains(response, 'aria-current="true"')
                self.assertContains(response, '<select name="host_location">')
                self.assertEqual(response.context['result_count'], 3)
                self.assertEqual([item['slug'] for item in response.context['items']],
                                 ['test-2026', 'test-2025', 'test-no-year'])
                self.assertEqual(response.context['reset_filters_url'], '/exams-list/?exam_category=HSG+THCS')

    def test_legacy_page_only_and_empty_filter_form_can_still_open_all_exams(self):
        response = self.client.get(self.list_path, {'compare_milestones': '0', 'keyword': '', 'year': ''})
        self.assertEqual(response.context['result_count'], 4)
        with patch.object(ExamsListView, 'paginate_by', 1):
            response = self.client.get(self.list_path, {'page': '2'})
            self.assertEqual(response.context['current_page'], 2)
            first_page = self.client.get(response.context['first_page_href'])
        self.assertEqual(first_page.context['result_count'], 4)
        self.assertEqual(first_page.context['current_page'], 1)

    def test_signed_in_results_show_applied_progress_filters(self):
        user = get_user_model().objects.create_user(username='exam-library-user')
        profile = Profile.objects.create(user=user)
        ExamUserProgress.objects.create(user=profile, exam_tag=ExamTag.objects.get(slug='test-2026'),
                                        earned_points=10, total_points=10, percent=100)
        self.client.force_login(user)

        response = self.client.get(self.list_path, {
            'exam_category': 'HSG THCS', 'hide_completed': '1', 'compare_milestones': '1',
        })
        self.assertContains(response, 'class="exam-filter-options"')
        self.assertContains(response, 'name="hide_completed" value="1" checked')
        self.assertContains(response, 'name="compare_milestones" value="1" checked')
        self.assertContains(response, 'class="exam-progress-column"')
        self.assertEqual([item['slug'] for item in response.context['items']], ['test-2025', 'test-no-year'])

    def test_detail_back_link_preserves_group_filters_and_page(self):
        query = 'exam_category=HSG+THCS&keyword=Test&page=2&compare_milestones=0'
        with patch.object(ExamsListView, 'paginate_by', 1):
            response = self.client.get(f'{self.list_path}?{query}')
        self.assertEqual(response.context['current_page'], 2)
        detail_url = response.context['items'][0]['detail_url'] + response.context['exam_detail_query']
        detail = self.client.get(detail_url)
        self.assertContains(detail, f'href="{escape(self.list_path + "?" + query)}"')

    def test_direct_detail_and_unrelated_return_urls_fall_back_to_category(self):
        detail_path = '/exams/test-2025/'
        for query in ('', '?' + urlencode({'from_list': 'https://example.org/exams/'})):
            with self.subTest(query=query):
                response = self.client.get(detail_path + query)
                self.assertEqual(response.context['exam_list_url'], '/exams-list/?exam_category=HSG+THCS')
