from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils.html import escape

from judge.models import ExamCategory, ExamTag, ExamUserProgress, Profile
from judge.utils.exams import build_exam_snapshots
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
        ExamTag.objects.create(slug='test-no-year', name='Test with no year', category=school)
        ExamTag.objects.create(slug='test-private', name='Private test', category=school, year=2010, is_public=False)
        ExamTag.objects.create(slug='test-uncategorized', name='Uncategorized test')
        build_exam_snapshots()

    def test_home_shows_cards_counted_from_public_exams(self):
        response = self.client.get(self.list_path)
        self.assertContains(response, 'class="exam-category-grid"')
        self.assertNotContains(response, 'class="table striped exam-list-table"')
        self.assertEqual(response.context['category_cards'], [{
            'name': 'HSG THCS', 'href': '/exams-list/?exam_category=HSG+THCS', 'selected': False,
            'count': 3, 'first_year': 2025, 'last_year': 2026,
        }])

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
