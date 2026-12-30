from unittest.mock import patch

from django.contrib.auth.models import Group, Permission
from django.test import TestCase, override_settings
from django.urls import reverse

from judge.models import (ContestParticipation, Judge, Language, Problem, ProblemDataManifest, Profile,
                          StorageProblemUsage, Submission)
from judge.models.tests.util import (
    create_contest, create_contest_participation, create_contest_problem, create_problem, create_user,
)
from judge.utils.remote_data import manifest_digest


@override_settings(REMOTE_JUDGING_ENABLED=True, REMOTE_JUDGE_DATA_URL='https://oj.example/judge/remote-data/',
                   STORAGE_ENSURE_READY_ENABLED=False)
class RemoteJudgeSelectionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = create_user('remote-selection-admin', is_staff=True, is_superuser=True)
        cls.python = Language.get_python3()
        cls.cpp, _ = Language.objects.get_or_create(key='CPP17', defaults={'name': 'C++17'})
        languages = (cls.python.key, cls.cpp.key)
        cls.root = create_problem('remote-selection-root', is_public=True, allowed_languages=languages)
        cls.mirror = create_problem('remote-selection-mirror', mirror_of=cls.root, is_public=True,
                                    allowed_languages=languages)
        manifest = {'version': 1, 'problem_id': cls.root.pk, 'files': []}
        sha256 = manifest_digest(manifest)
        cls.publication = ProblemDataManifest.objects.create(problem=cls.root, manifest=manifest, sha256=sha256,
                                                              ready_sha256=sha256)
        cls.local = Judge.objects.create(name='selection-local', online=True)
        cls.local.problems.add(cls.root)
        cls.local.runtimes.add(cls.cpp)
        cls.remote = Judge.objects.create(name='selection-remote', online=True, is_remote=True,
                                          supports_remote_data=True)
        cls.remote.runtimes.add(cls.python)

    def setUp(self):
        self.client.force_login(self.admin)

    def get_submit(self, problem=None):
        return self.client.get(reverse('problem_submit', args=[(problem or self.mirror).code]))

    def post_submission(self, language):
        return self.client.post(reverse('problem_submit', args=[self.mirror.code]), {
            'language': language.pk, 'source': 'print(1)', 'judge': self.remote.name,
        })

    def test_cold_remote_is_listed_for_root_and_mirror_with_its_language(self):
        self.assertFalse(self.remote.problems.exists())
        for problem in (self.root, self.mirror):
            with self.subTest(problem=problem.code):
                detail = self.client.get(reverse('problem_detail', args=[problem.code]))
                self.assertContains(detail, '>%s</a>' % self.remote.name)
                self.assertContains(detail, '>%s</a>' % self.local.name)
                response = self.get_submit(problem)
                self.assertContains(response, 'value="%s"' % self.remote.name)
                self.assertContains(response, 'value="%s"' % self.local.name)
                form = response.context_data['form']
                self.assertCountEqual(form.fields['language'].queryset, [self.python, self.cpp])
                self.assertEqual(form.judge_languages, {
                    self.remote.name: [self.python.pk], self.local.name: [self.cpp.pk],
                })

    def test_selected_remote_is_sent_to_bridge_for_mirror_root(self):
        def accept(packet):
            return {'name': 'submission-received', 'submission-id': packet['submission-id']}

        with patch('judge.judgeapi.judge_request', side_effect=accept) as dispatch:
            with self.captureOnCommitCallbacks() as schedule:
                response = self.post_submission(self.python)
            with self.captureOnCommitCallbacks(execute=True):
                for callback in schedule:
                    callback()
        self.assertEqual(response.status_code, 302)
        dispatch.assert_called_once()
        packet = dispatch.call_args.args[0]
        self.assertEqual(packet['judge-id'], self.remote.name)
        self.assertEqual(packet['problem-id'], self.root.code)
        self.assertEqual(packet['language'], self.python.key)
        self.assertEqual(Submission.objects.get(pk=packet['submission-id']).status, 'QU')

    def test_remote_rejects_language_it_does_not_support(self):
        response = self.post_submission(self.cpp)
        self.assertContains(response, 'The selected judge does not support this language.')
        self.assertFalse(Submission.objects.exists())

    def test_post_revalidates_manifest_readiness(self):
        self.assertContains(self.get_submit(), 'value="%s"' % self.remote.name)
        ProblemDataManifest.objects.filter(pk=self.publication.pk).update(ready_sha256='')
        response = self.post_submission(self.python)
        self.assertEqual(response.status_code, 200)
        self.assertIn('judge', response.context_data['form'].errors)
        self.assertFalse(Submission.objects.exists())

    def test_remote_must_be_connected_enabled_and_capable_even_with_inventory(self):
        self.remote.problems.add(self.root)
        for changes in ({'online': False}, {'is_disabled': True}, {'supports_remote_data': False}):
            with self.subTest(changes=changes):
                state = {'online': True, 'is_disabled': False, 'supports_remote_data': True}
                state.update(changes)
                Judge.objects.filter(pk=self.remote.pk).update(**state)
                self.assertNotContains(self.get_submit(), 'value="%s"' % self.remote.name)

    def test_manual_mirror_and_feature_disable_exclude_remote_without_hiding_local(self):
        with self.settings(REMOTE_JUDGING_ENABLED=False):
            self.assertNotContains(self.get_submit(), 'value="%s"' % self.remote.name)
        Problem.objects.filter(pk=self.mirror.pk).update(is_manually_managed=True)
        response = self.get_submit()
        self.assertNotContains(response, 'value="%s"' % self.remote.name)
        self.assertContains(response, 'value="%s"' % self.local.name)

    def test_contest_judge_ban_affects_live_but_not_virtual_selection(self):
        contest = create_contest('remote-selection-contest', is_visible=True)
        create_contest_problem(contest=contest, problem=self.mirror)
        contest.banned_judges.add(self.remote)
        participation = create_contest_participation(contest=contest, user=self.admin.profile)
        Profile.objects.filter(pk=self.admin.profile.pk).update(current_contest=participation)
        self.assertNotContains(self.get_submit(), 'value="%s"' % self.remote.name)
        self.assertIn('judge', self.post_submission(self.python).context_data['form'].errors)
        ContestParticipation.objects.filter(pk=participation.pk).update(virtual=1)
        self.assertContains(self.get_submit(), 'value="%s"' % self.remote.name)

    def test_root_bans_hide_both_kinds_of_judge_and_reject_direct_selection(self):
        self.root.banned_judges.add(self.local, self.remote)
        for problem in (self.root, self.mirror):
            with self.subTest(problem=problem.code):
                detail = self.client.get(reverse('problem_detail', args=[problem.code]))
                page = self.get_submit(problem)
                self.assertCountEqual(page.context_data['form'].fields['language'].queryset, [self.python, self.cpp])
                for judge, language in ((self.remote, self.python), (self.local, self.cpp)):
                    self.assertNotContains(detail, '>%s</a>' % judge.name)
                    self.assertNotContains(page, 'value="%s"' % judge.name)
                    response = self.client.post(reverse('problem_submit', args=[problem.code]), {
                        'language': language.pk, 'source': 'print(1)', 'judge': judge.name,
                    })
                    self.assertIn('judge', response.context_data['form'].errors)
        self.assertFalse(Submission.objects.exists())
        self.assertTrue(self.local.problems.filter(pk=self.root.pk).exists())

    def test_automatic_submission_still_queues_when_all_judges_are_banned(self):
        self.root.banned_judges.add(self.local, self.remote)
        self.client.force_login(create_user('ban-submit-user'))

        def accept(packet):
            return {'name': 'submission-received', 'submission-id': packet['submission-id']}

        with patch('judge.judgeapi.judge_request', side_effect=accept) as dispatch:
            with self.captureOnCommitCallbacks() as schedule:
                response = self.client.post(reverse('problem_submit', args=[self.mirror.code]), {
                    'language': self.python.pk, 'source': 'print(1)',
                })
            with self.captureOnCommitCallbacks(execute=True):
                for callback in schedule:
                    callback()
        self.assertEqual(response.status_code, 302)
        dispatch.assert_called_once()
        packet = dispatch.call_args.args[0]
        self.assertFalse(packet['judge-id'])
        self.assertCountEqual(packet['banned-judges'], [self.local.name, self.remote.name])
        self.assertEqual(Submission.objects.get(pk=packet['submission-id']).status, 'QU')

    def test_select_permission_is_independent_of_problem_editing(self):
        editor = create_user('selection-editor', user_permissions=('edit_own_problem', 'edit_all_problem'))
        self.assertTrue(self.mirror.is_editable_by(editor))
        for user in (editor, create_user('selection-user')):
            self.client.force_login(user)
            self.assertNotContains(self.get_submit(), 'select name="judge"')
            for judge, lang in ((self.local, self.cpp), (self.remote, self.python)):
                response = self.client.post(reverse('problem_submit', args=[self.mirror.code]), {
                    'language': lang.pk, 'source': 'print(1)', 'judge': judge.name,
                })
                self.assertIn('judge', response.context_data['form'].errors)
        self.assertFalse(Submission.objects.exists())

    def test_group_permission_is_rechecked_on_submit(self):
        group = Group.objects.create(name='judge operators')
        permission = Permission.objects.get(content_type__app_label='judge', codename='select_judge')
        self.assertEqual(permission.name, 'Chọn máy chấm')
        group.permissions.add(permission)
        user = create_user('selection-member')
        user.groups.add(group)
        self.client.force_login(user)
        page = self.get_submit()
        self.assertContains(page, 'value="%s"' % self.remote.name)
        self.assertContains(page, 'value="%s"' % self.local.name)
        group.permissions.remove(permission)
        self.assertIn('judge', self.post_submission(self.python).context_data['form'].errors)
        self.assertFalse(Submission.objects.exists())

    def test_manual_only_runtime_requires_explicit_selection_even_with_permission(self):
        Judge.objects.filter(pk=self.remote.pk).update(manual_only=True)
        user = create_user('direct-selector', user_permissions=('select_judge',))
        self.assertFalse(self.mirror.is_editable_by(user))
        self.client.force_login(user)
        page = self.get_submit()
        self.assertContains(page, self.remote.name + ' (manual only)')
        self.assertContains(page, 'data-placeholder="Automatic"')
        self.assertEqual(page.context_data['form'].manual_language_ids, {self.python.pk})
        for target in ('', self.local.name):
            response = self.client.post(reverse('problem_submit', args=[self.mirror.code]), {
                'language': self.python.pk, 'source': 'print(1)', 'judge': target,
            })
            self.assertIn('judge', response.context_data['form'].errors)
        self.assertFalse(Submission.objects.exists())
        with patch('judge.models.submission.Submission.judge') as dispatch, self.captureOnCommitCallbacks(execute=True):
            response = self.post_submission(self.python)
        self.assertEqual(response.status_code, 302)
        dispatch.assert_called_once_with(force_judge=True, judge_id=self.remote.name)

    def test_shared_runtime_allows_automatic_dispatch_for_selectors(self):
        Judge.objects.filter(pk=self.remote.pk).update(manual_only=True)
        self.local.runtimes.add(self.python)
        form = self.get_submit().context_data['form']
        self.assertNotIn(self.python.pk, form.manual_language_ids)
        self.assertIn(self.remote.name, form.judge_languages)
        with patch('judge.models.submission.Submission.judge') as dispatch, self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse('problem_submit', args=[self.mirror.code]), {
                'language': self.python.pk, 'source': 'print(1)', 'judge': '',
            })
        self.assertEqual(response.status_code, 302)
        dispatch.assert_called_once_with(force_judge=True, judge_id='')

    def test_manual_only_language_does_not_leak_into_automatic_or_archived_fallback(self):
        Judge.objects.filter(pk=self.remote.pk).update(manual_only=True)
        self.client.force_login(create_user('auto-selector'))
        self.assertEqual(list(self.get_submit().context_data['form'].fields['language'].queryset), [self.cpp])
        self.local.problems.clear()
        StorageProblemUsage.objects.create(problem=self.root, code=self.root.code, local_status='missing',
                                           r2_status='READY', stale=False)
        self.assertEqual(list(self.get_submit().context_data['form'].fields['language'].queryset), [self.cpp])
        response = self.client.post(reverse('problem_submit', args=[self.mirror.code]), {
            'language': self.python.pk, 'source': 'print(1)',
        })
        self.assertIn('language', response.context_data['form'].errors)
        self.assertFalse(Submission.objects.exists())

    def test_judges_becoming_unavailable_between_get_and_post_are_rejected(self):
        for judge, lang in ((self.local, self.cpp), (self.remote, self.python)):
            for flag in ('online', 'is_disabled', 'is_blocked'):
                with self.subTest(judge=judge.name, flag=flag):
                    self.assertContains(self.get_submit(), 'value="%s"' % judge.name)
                    Judge.objects.filter(pk=judge.pk).update(**{flag: flag != 'online'})
                    response = self.client.post(reverse('problem_submit', args=[self.mirror.code]), {
                        'language': lang.pk, 'source': 'print(1)', 'judge': judge.name,
                    })
                    self.assertIn('judge', response.context_data['form'].errors)
                    Judge.objects.filter(pk=judge.pk).update(**{flag: flag == 'online'})
        self.assertFalse(Submission.objects.exists())
