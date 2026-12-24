from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from lxml import html

from judge.models import Language, PinnedProblem, Problem, ProblemType, SiteContentSettings, Submission
from judge.models.tests.util import create_organization, create_problem, create_user


class PinnedProblemTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.settings = SiteContentSettings.objects.get(pk=1)
        cls.problems = [create_problem(f'pin_{index:02d}', is_public=True) for index in range(51)]
        cls.superuser = create_user('pin-admin', is_staff=True, is_superuser=True)
        cls.staff = create_user('pin-staff', is_staff=True, user_permissions=('change_sitecontentsettings',))
        cls.user = create_user('pin-user')

    def setUp(self):
        cache.clear()
        self.list_url = reverse('problem_list')
        self.admin_url = reverse('admin:judge_sitecontentsettings_change', args=[self.settings.pk])
        self.search_url = reverse('admin:judge_sitecontentsettings_pinned_problem_select2')

    def pin(self, *problems):
        return self.settings.problem_pins.bulk_create([
            PinnedProblem(site_content_settings=self.settings, problem=problem, position=position)
            for position, problem in enumerate(problems, start=1)
        ])

    def admin_form(self, problems=(), *, existing=(), positions=None, deleted=()):
        rows = [(pin.pk, pin.problem_id) for pin in existing] + [('', problem.pk) for problem in problems]
        data = {
            'welcome_enabled': 'on',
            'welcome_title': self.settings.welcome_title,
            'welcome_body': self.settings.welcome_body,
            'exam_contribution_url': self.settings.exam_contribution_url,
            'problem_pins-TOTAL_FORMS': len(rows),
            'problem_pins-INITIAL_FORMS': len(existing),
            '_save': 'Save',
        }
        for index, (pin_id, problem_id) in enumerate(rows):
            prefix = f'problem_pins-{index}'
            data.update({
                f'{prefix}-id': pin_id,
                f'{prefix}-problem': problem_id,
                f'{prefix}-position': index + 1 if positions is None else positions[index],
            })
            if pin_id in deleted:
                data[f'{prefix}-DELETE'] = 'on'
        return data

    def pin_formset(self, response):
        return response.context['inline_admin_formsets'][0].formset

    def problem_rows(self, response):
        self.assertEqual(response.status_code, 200)
        return html.fromstring(response.content).xpath('//*[@id="problem-table"]/tbody/tr')

    def problem_codes(self, response):
        return [row.xpath('./td[@class="problem-code"]/a/text()')[0] for row in self.problem_rows(response)]

    def test_admin_validates_limit_and_allows_clearing(self):
        self.client.force_login(self.superuser)
        self.assertEqual(self.client.post(self.admin_url, self.admin_form(self.problems[1:])).status_code, 302)
        saved = list(self.settings.problem_pins.all())
        self.assertEqual(len(saved), 50)

        response = self.client.post(self.admin_url, self.admin_form(self.problems[:1], existing=saved))
        self.assertEqual(self.pin_formset(response).non_form_errors().as_data()[0].code, 'too_many_forms')
        self.assertEqual(self.settings.problem_pins.count(), 50)

        form = self.admin_form(existing=saved, deleted=[pin.pk for pin in saved])
        self.assertEqual(self.client.post(self.admin_url, form).status_code, 302)
        self.assertFalse(self.settings.problem_pins.exists())

    def test_admin_swaps_positions_and_rejects_duplicate_rows(self):
        first, second = self.problems[:2]
        self.pin(first, second)
        self.client.force_login(self.superuser)
        saved = list(self.settings.problem_pins.all())

        duplicate_order = self.admin_form(existing=saved, positions=(1, 1))
        response = self.client.post(self.admin_url, duplicate_order)
        self.assertIn('position', self.pin_formset(response).forms[1].errors)

        outside_limit = self.admin_form(existing=saved, positions=(1, 51))
        response = self.client.post(self.admin_url, outside_limit)
        self.assertIn('position', self.pin_formset(response).forms[1].errors)

        duplicate_problem = self.admin_form(existing=saved)
        duplicate_problem['problem_pins-1-problem'] = first.pk
        response = self.client.post(self.admin_url, duplicate_problem)
        self.assertIn('problem', self.pin_formset(response).forms[1].errors)

        stale = self.admin_form(existing=saved[:1])
        response = self.client.post(self.admin_url, stale)
        self.assertTrue(self.pin_formset(response).non_form_errors())

        reorder = self.admin_form(existing=saved, positions=(2, 1))
        self.assertEqual(self.client.post(self.admin_url, reorder).status_code, 302)
        self.assertEqual(list(self.settings.problem_pins.values_list('pk', flat=True)), [saved[1].pk, saved[0].pk])
        response = self.client.get(self.list_url, {'order': 'code'})
        self.assertEqual(self.problem_codes(response)[:2], [second.code, first.code])

    def test_admin_search_and_form_require_eligible_problems_and_superuser(self):
        public = self.problems[0]
        private = create_problem('pin_hidden')
        org_private = create_problem('pin_org_private', is_public=True, is_organization_private=True)
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(self.search_url, {'term': 'pin'}).status_code, 403)
        self.assertEqual(self.client.post(self.admin_url, self.admin_form([public])).status_code, 403)

        self.client.force_login(self.superuser)
        for problem in (public, private, org_private):
            with self.subTest(problem=problem.code):
                results = self.client.get(self.search_url, {'term': problem.code}).json()['results']
                self.assertEqual([result['id'] for result in results], [public.pk] if problem == public else [])
                if problem != public:
                    response = self.client.post(self.admin_url, self.admin_form([problem]))
                    self.assertIn('problem', self.pin_formset(response).forms[0].errors)
        self.assertFalse(self.settings.problem_pins.exists())
        Problem.objects.filter(pk=public.pk).update(name='Searchable title')
        results = self.client.get(self.search_url, {'term': 'Searchable title'}).json()['results']
        self.assertEqual(results, [{'id': public.pk, 'text': f'{public.code} - Searchable title'}])

    def test_sort_and_pagination_keep_fifty_pins_first(self):
        problems = self.problems[1:][::-1]
        self.pin(*problems)
        pins = [problem.code for problem in problems]
        for order in ('code', '-code'):
            with self.subTest(order=order):
                self.assertEqual(self.problem_codes(self.client.get(self.list_url, {'order': order})), pins)
                page_two = self.client.get(self.list_url, {'order': order, 'page': 2})
                self.assertEqual(self.problem_codes(page_two), [self.problems[0].code])
                self.assertNotContains(page_two, 'fa-thumb-tack')

        response = self.client.get(self.list_url, {'search': self.problems[0].code})
        self.assertEqual(self.problem_codes(response), [self.problems[0].code])

    def test_submission_count_column_sorts_after_pins_before_pagination(self):
        most, next_most = self.problems[:2]
        pinned = self.problems[-1]
        self.pin(pinned)
        language = Language.get_python3()
        for problem in (most, most, next_most):
            Submission.objects.create(problem=problem, user=self.user.profile, language=language)

        response = self.client.get(self.list_url, HTTP_ACCEPT_LANGUAGE='en')
        header = html.fromstring(response.content).xpath('//th[@class="submission-count"]/a')[0]
        self.assertEqual(header.text_content(), 'Subs')
        self.assertEqual(header.get('href'), self.list_url + '?order=-submission_count')

        descending = self.client.get(self.list_url, {'order': '-submission_count'})
        self.assertEqual(self.problem_codes(descending)[:3], [pinned.code, most.code, next_most.code])
        self.assertEqual([row.xpath('./td[@class="submission-count"]/text()')[0]
                          for row in self.problem_rows(descending)[:3]], ['0', '2', '1'])
        ascending = self.client.get(self.list_url, {'order': 'submission_count'})
        self.assertEqual(self.problem_codes(ascending)[0], pinned.code)
        self.assertEqual(self.problem_codes(ascending)[-1], next_most.code)
        page_two = self.client.get(self.list_url, {'order': 'submission_count', 'page': 2})
        self.assertEqual(self.problem_codes(page_two), [most.code])

    def test_type_filter_counts_a_pinned_problem_once(self):
        first_type = ProblemType.objects.create(name='pin_type_first', full_name='First type')
        second_type = ProblemType.objects.create(name='pin_type_second', full_name='Second type')
        unpinned, pinned, unmatched = self.problems[:3]
        unpinned.types.add(first_type)
        pinned.types.add(first_type, second_type)
        self.pin(unmatched, pinned)

        response = self.client.get(self.list_url, {'type': [first_type.pk, second_type.pk]})

        self.assertEqual(self.problem_codes(response), [pinned.code, unpinned.code])
        self.assertEqual(response.context_data['paginator'].count, 2)

    @override_settings(ENABLE_FTS=True)
    def test_full_text_search_keeps_matching_pins_first(self):
        normal, pinned, more_relevant, excluded = self.problems[:4]
        Problem.objects.filter(pk__in=(normal.pk, pinned.pk, more_relevant.pk)).update(name='Searchable needle')
        Problem.objects.filter(pk=more_relevant.pk).update(points=10)
        self.pin(excluded, pinned)

        def search_with_relevance(queryset, query):
            return queryset.filter(name__icontains=query).extra(
                select={'relevance': 'judge_problem.points'}, order_by=['-relevance', 'id'],
            )

        with patch('judge.views.problem.ProblemList.apply_full_text', side_effect=search_with_relevance):
            for order, expected in (('code', [normal, more_relevant]), ('solved', [more_relevant, normal])):
                with self.subTest(order=order):
                    response = self.client.get(self.list_url, {'search': 'needle', 'full_text': 1, 'order': order})
                    expected_codes = [problem.code for problem in (pinned, *expected)]
                    self.assertEqual(self.problem_codes(response), expected_codes)

    def test_pins_follow_status_and_hide_solved(self):
        unseen, attempted, solved, regular = self.problems[:4]
        self.pin(unseen, attempted, solved)
        language = Language.get_python3()
        Submission.objects.create(user=self.user.profile, problem=attempted, language=language,
                                  status='D', result='AC', case_points=50, case_total=100)
        for problem in (solved, regular):
            Submission.objects.create(user=self.user.profile, problem=problem, language=language,
                                      status='D', result='AC', case_points=100, case_total=100)
        self.client.force_login(self.user)
        response = self.client.get(self.list_url, {'order': '-solved'})
        rows = self.problem_rows(response)
        self.assertEqual(self.problem_codes(response)[:4], [unseen.code, attempted.code, solved.code, regular.code])
        for row, status in zip(rows, ('new', 'attempted', 'solved')):
            self.assertIn('problem-pin-' + status, row.xpath('./td[1]//i/@class')[0])

        response = self.client.get(self.list_url, {'hide_solved': 1, 'order': 'code'})
        self.assertEqual(self.problem_codes(response)[:2], [unseen.code, attempted.code])
        self.assertNotIn(solved.code, self.problem_codes(response))

    def test_pins_are_public_only_and_scoped_to_global_list(self):
        regular, pinned = self.problems[:2]
        self.pin(pinned)
        organization = create_organization('Pins', slug='pinorg', is_open=True)
        organization.members.add(self.user.profile)
        regular.organizations.add(organization)
        pinned.organizations.add(organization)
        self.client.force_login(self.user)
        url = reverse('problem_list_organization', args=[organization.slug])
        response = self.client.get(url, {'order': 'code'})
        self.assertEqual(self.problem_codes(response), [regular.code, pinned.code])
        self.assertNotContains(response, 'fa-thumb-tack')

        pinned.authors.add(self.user.profile)
        Problem.objects.filter(pk=pinned.pk).update(is_organization_private=True)
        response = self.client.get(self.list_url, {'order': 'code'})
        self.assertEqual(self.problem_codes(response)[:2], [regular.code, pinned.code])
        self.assertNotContains(response, 'fa-thumb-tack')

        Problem.objects.filter(pk=pinned.pk).update(is_organization_private=False)
        self.assertEqual(self.problem_codes(self.client.get(self.list_url, {'order': 'code'}))[0], pinned.code)
