from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse

from judge.models import (ContestParticipation, ContestSubmission, Judge, Language, Problem, ProblemInvocation,
                          ProblemInvocationItem, Submission, SubmissionSource)
from judge.models.tests.util import (create_contest, create_contest_participation, create_contest_problem,
                                     create_problem, create_problem_type, create_user)


@override_settings(STORAGE_ENSURE_READY_ENABLED=False)
class ProblemJudgeBanTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = create_user('banadmin', is_staff=True, is_superuser=True)
        cls.staff = create_user('banstaff', is_staff=True,
                                user_permissions=('change_problem', 'edit_own_problem', 'edit_all_problem'))
        cls.language = Language.get_python3()
        cls.kind = create_problem_type('ban_type')
        defaults = {'allowed_languages': (cls.language.key,), 'types': (cls.kind.name,)}
        cls.root = create_problem('ban_root', **defaults)
        cls.mirror = create_problem('ban_mirror', mirror_of=cls.root, **defaults)
        cls.local = Judge.objects.create(name='ban-local')
        cls.remote = Judge.objects.create(name='ban-remote', is_remote=True)
        cls.root.banned_judges.add(cls.local)

    def submit_admin_form(self, problem, **fields):
        url = reverse('admin:judge_problem_change', args=[problem.pk])
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        data = {
            'code': problem.code, 'name': problem.name, 'time_limit': problem.time_limit,
            'memory_limit': problem.memory_limit, 'points': problem.points, 'group': problem.group_id,
            'types': self.kind.pk, 'allowed_languages': self.language.pk, 'mirror_of': problem.mirror_of_id or '',
            'submission_source_visibility_mode': problem.submission_source_visibility_mode,
            'testcase_visibility_mode': problem.testcase_visibility_mode,
            'testcase_result_visibility_mode': problem.testcase_result_visibility_mode,
            '_save': 'Save', **fields,
        }
        for inline in page.context['inline_admin_formsets']:
            formset = inline.formset
            data[formset.add_prefix('TOTAL_FORMS')] = data[formset.add_prefix('INITIAL_FORMS')] = 0
        response = self.client.post(url, data)
        if response.status_code == 200:
            self.fail(response.context['adminform'].form.errors.as_text())
        self.assertEqual(response.status_code, 302)
        return page

    def test_only_superuser_can_change_root_bans(self):
        self.client.force_login(self.staff)
        page = self.submit_admin_form(self.root, banned_judges=self.remote.pk)
        self.assertNotIn('banned_judges', page.context['adminform'].form.fields)
        self.assertEqual(list(self.root.banned_judges.all()), [self.local])

        self.client.force_login(self.admin)
        page = self.submit_admin_form(self.root, banned_judges=self.remote.pk)
        self.assertIn('banned_judges', page.context['adminform'].form.fields)
        self.assertEqual(list(self.mirror.banned_judges_for()), [self.remote])
        self.submit_admin_form(self.root)
        self.assertFalse(self.mirror.banned_judges_for().exists())

    def test_mirror_admin_displays_root_and_ignores_forged_overrides(self):
        self.client.force_login(self.admin)
        page = self.submit_admin_form(self.mirror, banned_judges=self.remote.pk)
        self.assertNotIn('banned_judges', page.context['adminform'].form.fields)
        self.assertContains(page, self.local.name)
        self.assertContains(page, reverse('admin:judge_problem_change', args=[self.root.pk]))
        self.assertFalse(self.mirror.banned_judges.exists())
        self.assertEqual(list(self.mirror.banned_judges_for()), [self.local])

    def test_conversion_repointing_and_detaching_do_not_copy_or_restore_bans(self):
        self.client.force_login(self.admin)
        target = create_problem('ban_target', is_locked=False)
        target.banned_judges.add(self.remote)
        stale = Problem.objects.get(pk=target.pk)
        self.submit_admin_form(target, mirror_of=self.root.pk, banned_judges=self.remote.pk)
        target.refresh_from_db()
        self.assertFalse(target.banned_judges.exists())
        self.assertEqual(list(target.banned_judges_for()), [self.local])
        with self.assertRaises(ValidationError), transaction.atomic():
            stale.banned_judges.add(self.remote)
        with self.assertRaises(ValidationError), transaction.atomic():
            self.remote.banned_problems.add(self.root, target)
        self.assertEqual(list(self.root.banned_judges.all()), [self.local])

        other = create_problem('other_root')
        other.banned_judges.add(self.remote)
        target.mirror_of = other
        target.save()
        self.assertEqual(list(target.banned_judges_for()), [self.remote])
        target.mirror_of = None
        target.save()
        self.assertFalse(target.banned_judges_for().exists())
        self.assertEqual(list(other.banned_judges.all()), [self.remote])

    def submission(self, problem, status='QU'):
        sub = Submission.objects.create(problem=problem, user=self.admin.profile, language=self.language, status=status)
        SubmissionSource.objects.create(submission=sub, source='print(1)')
        return sub

    def dispatch(self, submission, **kwargs):
        reply = {'name': 'submission-received', 'submission-id': submission.pk}
        with patch('judge.judgeapi.judge_request', return_value=reply) as send, \
                self.captureOnCommitCallbacks(execute=True):
            submission.judge(**kwargs)
        send.assert_called_once()
        packet = send.call_args.args[0]
        self.assertEqual(packet['problem-id'], self.root.code)
        return packet['banned-judges']

    def test_contest_bans_combine_once_for_live_and_spectate_only(self):
        contest = create_contest('ban_contest')
        contest.banned_judges.add(self.local, self.remote)
        cp = create_contest_problem(contest, self.mirror)
        participation = create_contest_participation(contest, self.admin.profile)
        sub = self.submission(self.mirror)
        ContestSubmission.objects.create(submission=sub, problem=cp, participation=participation)
        self.assertCountEqual(self.dispatch(sub), [self.local.name, self.remote.name])
        for mode, expected in ((ContestParticipation.SPECTATE, [self.local.name, self.remote.name]),
                               (1, [self.local.name])):
            with self.subTest(mode=mode):
                ContestParticipation.objects.filter(pk=participation.pk).update(virtual=mode)
                Submission.objects.filter(pk=sub.pk).update(status='D')
                self.assertCountEqual(self.dispatch(sub, rejudge=True), expected)

    def test_invocation_and_batch_rejudge_take_current_root_bans(self):
        sub = self.submission(self.root)
        invocation = ProblemInvocation.objects.create(problem=self.root, created_by=self.admin)
        ProblemInvocationItem.objects.create(invocation=invocation, submission=sub, language=self.language,
                                            filename='test.py', expected_overall='AC')
        self.assertEqual(self.dispatch(sub), [self.local.name])
        self.root.banned_judges.set([self.remote])
        self.assertEqual(self.dispatch(self.submission(self.mirror, status='D'), batch_rejudge=True),
                         [self.remote.name])

    def test_all_bans_are_loaded_in_one_query(self):
        self.root.banned_judges.add(self.remote)
        contest = create_contest('ban_queries')
        participation = create_contest_participation(contest, self.admin.profile)
        contest.banned_judges.add(self.local)
        participation = ContestParticipation.objects.get(pk=participation.pk)
        with self.assertNumQueries(1):
            names = list(self.mirror.banned_judges_for(participation).values_list('name', flat=True))
        self.assertCountEqual(names, [self.local.name, self.remote.name])
