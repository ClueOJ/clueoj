from django.test import TestCase
from django.urls import reverse

from judge.forms import LanguageLimitForm, ProblemEditForm
from judge.jinja2.filesize import kbsimpleformat
from judge.models import Language
from judge.models.tests.util import (create_contest, create_contest_problem, create_problem, create_problem_type,
                                     create_user)


class ProblemMemoryLimitTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.language = Language.get_python3()
        cls.problem = create_problem('memorylimit', is_public=True, memory_limit=1536 * 1024,
                                     allowed_languages=(cls.language.key,))

    def test_problem_and_language_limits_in_kib(self):
        kind = create_problem_type('memory')
        problem_data = {
            'code': 'memorytest', 'name': 'Memory test', 'time_limit': 1, 'points': 10,
            'group': self.problem.group_id, 'types': [kind.pk],
            'testcase_visibility_mode': self.problem.testcase_visibility_mode,
        }
        language_data = {'language': self.language.pk, 'time_limit': 1}
        for form, data in ((ProblemEditForm, problem_data), (LanguageLimitForm, language_data)):
            for limit in (1024 * 1024, 1024 * 1024 + 1, 1536 * 1024):
                with self.subTest(form=form.__name__, limit=limit):
                    bound = form({**data, 'memory_limit': limit})
                    self.assertTrue(bound.is_valid(), bound.errors)
                    self.assertEqual(bound.cleaned_data['memory_limit'], limit)
            above = form({**data, 'memory_limit': 1536 * 1024 + 1})
            self.assertTrue(above.has_error('memory_limit', 'max_value'))

    def test_compact_memory_units(self):
        for mib, expected in ((512, '512M'), (1024, '1G'), (1280, '1.25G'), (1536, '1.5G')):
            with self.subTest(mib=mib):
                self.assertEqual(kbsimpleformat(mib * 1024), expected)

    def test_problem_and_contest_pages_show_fractional_gib(self):
        self.problem.language_limits.create(language=self.language, time_limit=1, memory_limit=1280 * 1024)
        self.client.force_login(create_user('memoryadmin', is_superuser=True))
        for view in ('problem_detail', 'problem_raw'):
            with self.subTest(view=view):
                response = self.client.get(reverse(view, args=[self.problem.code]))
                self.assertContains(response, '1.5G')
                self.assertContains(response, '1.25G')

        contest = create_contest('memorycontest', is_visible=True)
        create_contest_problem(contest, self.problem)
        response = self.client.get(reverse('contest_all_problems', args=[contest.key]))
        self.assertContains(response, '1.5G')
