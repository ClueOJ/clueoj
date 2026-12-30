from unittest.mock import Mock, patch

from django.contrib import admin
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings

from judge.admin.runtime import JudgeAdmin
from judge.bridge.django_handler import DjangoHandler
from judge.bridge.judge_handler import JudgeHandler
from judge.bridge.judge_list import DeferredSubmission, JudgeList
from judge.judge_priority import BATCH_REJUDGE_PRIORITY, DEFAULT_PRIORITY, REJUDGE_PRIORITY
from judge.models import (Judge, Language, Problem, ProblemDataManifest, StorageProblemUsage, Submission,
                          SubmissionSource)
from judge.models.tests.util import create_problem, create_user
from judge.tests.remote_migrations import replay_remote_migration
from judge.utils.remote_data import CAPABILITY, manifest_digest


@override_settings(REMOTE_JUDGING_ENABLED=True, REMOTE_JUDGE_DATA_URL='https://oj.example/judge/remote-data/')
class RemoteJudgeRoutingTests(TestCase):
    def setUp(self):
        self.user = create_user(username='remoteauthor')
        self.language = Language.get_python3()
        self.root = create_problem(code='remoteroot')
        self.mirror = create_problem(code='remotemirror', mirror_of=self.root)
        self.local = Judge.objects.create(name='local-test', auth_key='local-key')
        self.remote = Judge.objects.create(name='remote-test', auth_key='remote-key', is_remote=True)
        manifest = {'version': 1, 'problem_id': self.root.pk, 'files': []}
        digest = manifest_digest(manifest)
        ProblemDataManifest.objects.create(problem=self.root, manifest=manifest, sha256=digest, ready_sha256=digest)

    def handler(self, judge):
        handler = object.__new__(JudgeHandler)
        handler.name = judge.name
        handler.capabilities = {CAPABILITY}
        handler.is_disabled = judge.is_disabled
        handler.manual_only = judge.manual_only
        handler.problems = {self.root.code: 0, self.mirror.code: 0}
        handler.executors = {self.language.key: {}}
        handler._working = False
        handler.load = 0
        handler.send = Mock()
        handler.request = Mock()
        handler.judges = JudgeList()
        return handler

    def submission(self, problem):
        return Submission.objects.create(problem=problem, user=self.user.profile, language=self.language)

    @patch('judge.bridge.judge_handler.threading.Thread')
    def test_manual_only_policy_is_active_before_registration_drains_queue(self, thread):
        Judge.objects.filter(pk=self.remote.pk).update(manual_only=True)
        remote = self.handler(self.remote)
        remote.client_address = ('127.0.0.1', 9999)
        remote.submit = Mock()
        judges = remote.judges
        automatic = self.submission(self.root)
        targeted = self.submission(self.mirror)
        judges.judge(automatic.pk, self.root.code, self.language.key, 'source', None, DEFAULT_PRIORITY)
        judges.judge(targeted.pk, self.root.code, self.language.key, 'source', remote.name, DEFAULT_PRIORITY)
        remote.on_handshake({'id': self.remote.name, 'key': self.remote.auth_key, 'problems': [],
                             'executors': {self.language.key: []}, 'capabilities': [CAPABILITY]})
        remote.submit.assert_called_once_with(targeted.pk, self.root.code, self.language.key, 'source')
        self.assertIn(automatic.pk, judges.node_map)

    def test_manual_only_skips_automatic_work_and_accepts_only_its_own_target(self):
        self.remote.manual_only = True
        remote = self.handler(self.remote)
        remote.submit = Mock()
        judges = remote.judges
        judges.register(remote)
        for priority in (DEFAULT_PRIORITY, REJUDGE_PRIORITY, BATCH_REJUDGE_PRIORITY):
            job = self.submission(self.root)
            judges.judge(job.pk, self.root.code, self.language.key, 'source', None, priority)
        other = self.submission(self.root)
        judges.judge(other.pk, self.root.code, self.language.key, 'source', self.local.name, DEFAULT_PRIORITY)
        judges.retry_queued()
        remote.submit.assert_not_called()
        targeted = self.submission(self.mirror)
        judges.judge(targeted.pk, self.root.code, self.language.key, 'source', remote.name, DEFAULT_PRIORITY)
        remote.submit.assert_called_once_with(targeted.pk, self.root.code, self.language.key, 'source')

    @patch('judge.models.submission._problem_data_local_usable', return_value=True)
    def test_busy_manual_judge_keeps_target_on_retry_and_respects_abort_and_disable(self, local_data):
        self.remote.manual_only = True
        remote, local = self.handler(self.remote), self.handler(self.local)
        remote._working = 999
        remote.submit, local.submit = Mock(), Mock()
        judges = remote.judges
        judges.judges.update((remote, local))
        aborted, pending = self.submission(self.root), self.submission(self.root)
        for job in (aborted, pending):
            judges.judge(job.pk, self.root.code, self.language.key, 'source', remote.name, DEFAULT_PRIORITY)
        self.assertEqual(set(judges.node_map), {aborted.pk, pending.pk})
        judges.abort(aborted.pk)
        judges.update_disable_judge(remote.name, True)
        remote._working = False
        judges.retry_queued()
        remote.submit.assert_not_called()
        local.submit.assert_not_called()
        judges.update_disable_judge(remote.name, False)
        remote.submit.assert_called_once_with(pending.pk, self.root.code, self.language.key, 'source')

    @override_settings(STORAGE_ENSURE_READY_ENABLED=False)
    def test_rejudging_a_targeted_submission_does_not_reuse_the_target(self):
        for options in ({'rejudge': True}, {'batch_rejudge': True}):
            sub = self.submission(self.root)
            Submission.objects.filter(pk=sub.pk).update(status='D', judged_on=self.remote)
            SubmissionSource.objects.create(submission=sub, source='print(1)')
            response = {'name': 'submission-received', 'submission-id': sub.pk}
            with patch('judge.judgeapi.judge_request', return_value=response) as dispatch, \
                    self.captureOnCommitCallbacks(execute=True):
                sub.judge(judge_id=self.remote.name, **options)
            self.assertIsNone(dispatch.call_args.args[0]['judge-id'])

    @override_settings(STORAGE_ENSURE_READY_ENABLED=True, STORAGE_PLATFORM_ENABLED=False)
    @patch('judge.models.submission._problem_data_local_usable', return_value=True)
    def test_banned_judges_stay_excluded_on_queue_retry_until_new_dispatch(self, local_data):
        self.root.banned_judges.add(self.local, self.remote)
        submission = self.submission(self.mirror)
        SubmissionSource.objects.create(submission=submission, source='print(1)')
        local, remote = self.handler(self.local), self.handler(self.remote)
        local.submit, remote.submit = Mock(), Mock()
        bridge = object.__new__(DjangoHandler)
        bridge.judges = JudgeList()
        bridge.judges.judges.update((local, remote))
        with patch('judge.judgeapi.judge_request', side_effect=bridge.on_submission) as send:
            with self.captureOnCommitCallbacks(execute=True):
                submission.judge()
            submission.refresh_from_db()
            self.assertEqual(submission.status, 'QU')
            token = submission.batch_scoring['dispatch_id']
            self.assertEqual(bridge.judges.dispatch_ids[submission.pk], token)
            self.root.banned_judges.remove(self.remote)
            with self.captureOnCommitCallbacks(execute=True):
                submission.judge(force_judge=True, ensure_ready_attempt=1)
            send.assert_called_once()
            bridge.judges.retry_queued()
            self.assertIn(submission.pk, bridge.judges.node_map)
            local.submit.assert_not_called()
            remote.submit.assert_not_called()

            bridge.judges.abort(submission.pk)
            Submission.objects.filter(pk=submission.pk).update(status='AB')
            with self.captureOnCommitCallbacks(execute=True):
                submission.judge(rejudge=True)
            self.assertNotEqual(send.call_args.args[0]['dispatch-id'], token)
            self.assertEqual(send.call_args.args[0]['banned-judges'], [self.local.name])
            local.submit.assert_not_called()
            remote.submit.assert_called_once()

    @patch('judge.models.problem_data.problem_data_storage.exists', return_value=False)
    def test_selection_reads_one_mirror_and_checks_local_files_once_for_the_fleet(self, exists):
        for remotes, locals_ in ((1, 1), (24, 4)):
            with self.subTest(remotes=remotes, locals=locals_):
                judges = JudgeList()
                fleet = [Judge(name='worker-%d-%d' % (remotes, i), is_remote=i < remotes)
                         for i in range(remotes + locals_)]
                Judge.objects.bulk_create(fleet)
                for worker in fleet:
                    handler = self.handler(worker)
                    handler.submit = Mock()
                    if worker.is_remote:
                        handler.problems = {}
                    judges.judges.add(handler)
                submission = self.submission(self.mirror)
                exists.reset_mock()
                # Judge flags, submitted problem with root, manifest, local file metadata.
                with self.assertNumQueries(4):
                    judges.judge(submission.pk, self.root.code, self.language.key, 'source', None, 0)
                exists.assert_called_once_with(self.root.code + '/init.yml')
                self.assertIn(judges.submission_map[submission.pk].name, [j.name for j in fleet if j.is_remote])

    def test_busy_fleet_queues_without_queries_and_reserves_last_slot_for_live_work(self):
        jobs = [self.submission(self.root) for _ in range(2)]
        judges = JudgeList()
        first, second = self.handler(self.remote), self.handler(Judge.objects.create(name='second', is_remote=True))
        for worker in (first, second):
            worker._working = 999
            worker.submit = Mock()
            judges.judges.add(worker)
        with self.assertNumQueries(0):
            judges.judge(jobs[0].pk, self.root.code, self.language.key, 'source', None, REJUDGE_PRIORITY)
        first._working = False
        judges.judge(jobs[1].pk, self.root.code, self.language.key, 'source', None, REJUDGE_PRIORITY)
        first.submit.assert_not_called()
        self.assertEqual(set(judges.node_map), {job.pk for job in jobs})
        second._working = False
        judges.retry_queued()
        self.assertIn(jobs[0].pk, judges.submission_map)

    def test_queued_dispatch_superseded_before_handoff_is_dropped(self):
        submission = self.submission(self.root)
        remote = self.handler(self.remote)
        judges = remote.judges
        judges.judge(submission.pk, self.root.code, self.language.key, 'source', None, 0, dispatch_id='old')
        Submission.objects.filter(pk=submission.pk).update(status='QU', batch_scoring={'dispatch_id': 'new'})
        with self.assertLogs('judge.bridge', level='WARNING'):
            judges.register(remote)
        remote.send.assert_not_called()
        self.assertNotIn(submission.pk, judges.node_map)
        self.assertNotIn(submission.pk, judges.submission_map)
        self.assertNotIn(submission.pk, judges.dispatch_ids)
        self.assertIn(remote, judges.judges)

    @patch('judge.models.submission._problem_data_local_usable', return_value=False)
    def test_retry_shares_unready_data_and_refreshes_judge_flags_on_next_pass(self, local_data):
        submission = self.submission(self.root)
        judges = JudgeList()
        judges.judge(submission.pk, self.root.code, self.language.key, 'source', None, 0)
        publication = ProblemDataManifest.objects.get(problem=self.root)
        ProblemDataManifest.objects.filter(pk=publication.pk).update(ready_sha256='')
        StorageProblemUsage.objects.create(problem=self.root, code=self.root.code, local_status='missing',
                                           r2_status='READY', stale=False)
        workers = [self.handler(worker) for worker in (self.remote, self.local, Judge.objects.create(name='other'))]
        for worker in workers:
            worker.submit = Mock()
        judges.judges.update(workers)
        # Judge flags, problem, manifest and bootstrap state, even with multiple idle judges.
        with self.assertNumQueries(4):
            judges.retry_queued()
        self.assertIn(submission.pk, judges.node_map)
        local_data.assert_called_once()

        ProblemDataManifest.objects.filter(pk=publication.pk).update(ready_sha256=publication.sha256)
        Judge.objects.filter(pk=self.remote.pk).update(is_remote=False)
        Judge.objects.filter(pk=self.local.pk).update(is_remote=True)
        judges.retry_queued()
        self.assertIs(judges.submission_map[submission.pk], workers[1])
        workers[1].submit.assert_called_once()

    def test_queue_keeps_distinct_originals_for_same_root(self):
        blocked = self.submission(self.mirror)
        ready = self.submission(self.root)
        Problem.objects.filter(pk=self.mirror.pk).update(is_manually_managed=True)
        remote = self.handler(self.remote)
        remote.submit = Mock()
        judges = JudgeList()
        for submission in (blocked, ready):
            judges.judge(submission.pk, self.root.code, self.language.key, 'source', None, 0)
        judges.register(remote)
        remote.submit.assert_called_once_with(ready.pk, self.root.code, self.language.key, 'source')
        self.assertIn(blocked.pk, judges.node_map)

    def test_each_remote_still_needs_its_own_capability_executor_and_cooldown(self):
        judges = JudgeList()
        submission = self.submission(self.root)
        workers = [self.handler(Judge.objects.create(name='remote-%d' % i, is_remote=True)) for i in range(6)]
        for worker in workers:
            worker.submit = Mock()
        workers[0].capabilities.clear()
        workers[1].executors.clear()
        workers[2]._remote_retry_after = float('inf')
        workers[3].is_disabled = True
        workers[5].problems = {}
        workers[5].load = 100
        judges.judges.update(workers)
        judges.judge(submission.pk, self.root.code, self.language.key, 'source', None, 0,
                     banned_judges=[workers[4].name])
        self.assertIs(judges.submission_map[submission.pk], workers[5])

    @patch('judge.bridge.judge_handler.threading.Timer')
    def test_manifest_revoked_after_selection_defers_same_dispatch_until_ready(self, timer):
        submission = self.submission(self.mirror)
        Submission.objects.filter(pk=submission.pk).update(status='QU', batch_scoring={'dispatch_id': 'run'})
        remote = self.handler(self.remote)
        judges = remote.judges
        judges.judges.add(remote)
        publication = ProblemDataManifest.objects.get(problem=self.root)
        dispatch = remote.submit

        def revoke_then_dispatch(*args):
            ProblemDataManifest.objects.filter(pk=publication.pk).update(ready_sha256='')
            dispatch(*args)

        with patch.object(remote, 'submit', side_effect=revoke_then_dispatch):
            judges.judge(submission.pk, self.root.code, self.language.key, 'source', None, 0, dispatch_id='run')
        remote.send.assert_not_called()
        self.assertIn(submission.pk, judges.node_map)
        self.assertEqual(judges.dispatch_ids[submission.pk], 'run')
        ProblemDataManifest.objects.filter(pk=publication.pk).update(ready_sha256=publication.sha256)
        judges.retry_queued()
        remote.send.assert_called_once()
        self.assertEqual(remote.send.call_args.args[0]['meta']['dispatch-id'], 'run')
        self.assertNotIn(submission.pk, judges.node_map)

    @patch('judge.models.submission._problem_data_local_usable', side_effect=[True, False])
    def test_local_eviction_between_selection_and_dispatch_stays_queued(self, local_data):
        submission = self.submission(self.root)
        local = self.handler(self.local)
        local.judges.judges.add(local)
        local.judges.judge(submission.pk, self.root.code, self.language.key, 'source', None, 0)
        self.assertEqual(local_data.call_count, 2)
        local.send.assert_not_called()
        self.assertIn(submission.pk, local.judges.node_map)

    def test_existing_default_is_local_and_local_can_judge_manual_root_and_mirror(self):
        self.assertFalse(self.local.is_remote)
        Problem.objects.filter(pk=self.root.pk).update(is_manually_managed=True)
        handler = self.handler(self.local)
        for problem in (self.root, self.mirror):
            with self.subTest(problem=problem.code):
                self.assertTrue(handler.can_judge(problem.code, self.language.key))

    def test_remote_can_judge_managed_root_and_mirror(self):
        handler = self.handler(self.remote)
        for problem in (self.root, self.mirror):
            with self.subTest(problem=problem.code):
                submission = self.submission(problem)
                self.assertTrue(handler.can_judge(self.root.code, self.language.key, submission_id=submission.pk))

    @patch('judge.models.submission._problem_data_local_usable', return_value=False)
    def test_stale_local_inventory_cannot_take_archived_root_or_mirror(self, local_data):
        for problem in (self.root, self.mirror):
            submission = self.submission(problem)
            self.assertFalse(self.handler(self.local).can_judge(
                self.root.code, self.language.key, submission_id=submission.pk))
            self.assertTrue(self.handler(self.remote).can_judge(
                self.root.code, self.language.key, submission_id=submission.pk))

    @patch('judge.models.submission._problem_data_local_usable', return_value=False)
    def test_direct_local_dispatch_rechecks_absent_files(self, local_data):
        submission = self.submission(self.root)
        handler = self.handler(self.local)
        handler.get_related_submission_data = Mock()
        with self.assertRaises(DeferredSubmission):
            handler.submit(submission.pk, self.root.code, self.language.key, 'print(1)')
        handler.get_related_submission_data.assert_not_called()
        handler.send.assert_not_called()

    @patch('judge.models.submission._problem_data_local_usable', return_value=False)
    def test_bootstrap_pending_stays_queued_until_manifest_ready(self, local_data):
        manifest = ProblemDataManifest.objects.get(problem=self.root)
        sha256 = manifest.sha256
        manifest.delete()
        StorageProblemUsage.objects.create(problem=self.root, code=self.root.code,
            local_status='missing', r2_status='READY', stale=False)
        submission = self.submission(self.root)
        local, remote = self.handler(self.local), self.handler(self.remote)
        local.submit, remote.submit = Mock(), Mock()
        judges = JudgeList()
        judges.judges.update((local, remote))
        judges.judge(submission.pk, self.root.code, self.language.key, 'source', None, 0)
        self.assertIn(submission.pk, judges.node_map)
        local.submit.assert_not_called()
        remote.submit.assert_not_called()
        ProblemDataManifest.objects.create(problem=self.root, manifest=manifest.manifest,
                                            sha256=sha256, ready_sha256=sha256)
        judges.retry_queued()
        local.submit.assert_not_called()
        remote.submit.assert_called_once()
        self.assertNotIn(submission.pk, judges.node_map)

    @patch('judge.models.submission._problem_data_local_usable', return_value=False)
    def test_disabled_remote_does_not_fall_back_to_local(self, local_data):
        submission = self.submission(self.root)
        local, remote = self.handler(self.local), self.handler(self.remote)
        remote.is_disabled = True
        local.submit, remote.submit = Mock(), Mock()
        judges = JudgeList()
        judges.judges.update((local, remote))
        judges.judge(submission.pk, self.root.code, self.language.key, 'source', None, 0)
        self.assertIn(submission.pk, judges.node_map)
        local.submit.assert_not_called()
        remote.submit.assert_not_called()

    @patch('judge.models.submission._problem_data_local_usable', return_value=True)
    def test_materialized_local_data_remains_eligible(self, local_data):
        self.assertTrue(self.handler(self.local).can_judge(self.root.code, self.language.key))

    def test_remote_blocks_manual_root_and_mirror_even_when_explicitly_selected(self):
        Problem.objects.filter(pk=self.root.pk).update(is_manually_managed=True)
        handler = self.handler(self.remote)
        for problem in (self.root, self.mirror):
            for selected in (None, self.remote.name):
                with self.subTest(problem=problem.code, selected=selected):
                    submission = self.submission(problem)
                    self.assertFalse(handler.can_judge(problem.code, self.language.key, selected))
                    self.assertFalse(handler.can_judge(self.root.code, self.language.key, selected,
                                                       submission_id=submission.pk))

    def test_remote_checks_submitted_problem_even_when_queue_contains_managed_root_code(self):
        Problem.objects.filter(pk=self.mirror.pk).update(is_manually_managed=True)
        submission = self.submission(self.mirror)
        self.assertFalse(self.handler(self.remote).can_judge(
            self.root.code, self.language.key, submission_id=submission.pk))

    def test_remote_reads_current_problem_flags_instead_of_caching_them(self):
        handler = self.handler(self.remote)
        self.assertTrue(handler.can_judge(self.root.code, self.language.key))
        Problem.objects.filter(pk=self.root.pk).update(is_manually_managed=True)
        self.assertFalse(handler.can_judge(self.root.code, self.language.key))

    def test_direct_dispatch_cannot_bypass_remote_restriction(self):
        Problem.objects.filter(pk=self.root.pk).update(is_manually_managed=True)
        submission = self.submission(self.mirror)
        handler = self.handler(self.remote)
        handler.get_related_submission_data = Mock()
        with self.assertRaises(DeferredSubmission):
            handler.submit(submission.pk, self.root.code, self.language.key, 'print(1)')
        handler.get_related_submission_data.assert_not_called()
        handler.send.assert_not_called()

    def test_automatic_scheduling_chooses_local_for_manual_mirror(self):
        Problem.objects.filter(pk=self.root.pk).update(is_manually_managed=True)
        submission = self.submission(self.mirror)
        local, remote = self.handler(self.local), self.handler(self.remote)
        local.submit, remote.submit = Mock(), Mock()
        judges = JudgeList()
        judges.judges.update((local, remote))
        judges.judge(submission.pk, self.root.code, self.language.key, 'source', None, 0)
        local.submit.assert_called_once()
        remote.submit.assert_not_called()

    def test_forced_remote_stays_queued_and_cannot_bypass_restriction(self):
        Problem.objects.filter(pk=self.root.pk).update(is_manually_managed=True)
        submission = self.submission(self.mirror)
        local, remote = self.handler(self.local), self.handler(self.remote)
        local.submit, remote.submit = Mock(), Mock()
        judges = JudgeList()
        judges.judges.update((local, remote))
        judges.judge(submission.pk, self.root.code, self.language.key, 'source', self.remote.name, 0)
        self.assertIn(submission.pk, judges.node_map)
        local.submit.assert_not_called()
        remote.submit.assert_not_called()

    def test_queued_job_rechecks_manual_flag_when_remote_becomes_free(self):
        submission = self.submission(self.mirror)
        remote = self.handler(self.remote)
        remote.submit = Mock()
        remote._working = 999
        judges = JudgeList()
        judges.judges.add(remote)
        judges.judge(submission.pk, self.root.code, self.language.key, 'source', None, 0)
        Problem.objects.filter(pk=self.root.pk).update(is_manually_managed=True)
        remote._working = False
        judges._handle_free_judge(remote)
        self.assertIn(submission.pk, judges.node_map)
        remote.submit.assert_not_called()
        Problem.objects.filter(pk=self.root.pk).update(is_manually_managed=False)
        publication = ProblemDataManifest.objects.get(problem=self.root)
        digest = manifest_digest(publication.manifest)
        ProblemDataManifest.objects.filter(pk=publication.pk).update(sha256=digest, ready_sha256=digest)
        judges._handle_free_judge(remote)
        remote.submit.assert_called_once()
        self.assertNotIn(submission.pk, judges.node_map)

    @patch('judge.bridge.judge_handler.threading.Thread')
    def test_old_handshake_checks_remote_policy_before_first_queued_dispatch(self, thread):
        Problem.objects.filter(pk=self.root.pk).update(is_manually_managed=True)
        submission = self.submission(self.mirror)
        judges = JudgeList()
        judges.judge(submission.pk, self.root.code, self.language.key, 'source', None, 0)
        handler = self.handler(self.remote)
        handler.judges = judges
        handler.client_address = ('127.0.0.1', 9999)
        handler._connected = Mock()
        handler.submit = Mock()
        # Existing judges send no location, manifest, or version capability.
        handler.on_handshake({'id': self.remote.name, 'key': self.remote.auth_key,
                              'problems': [(self.root.code, 0)], 'executors': {self.language.key: {}}})
        handler.send.assert_called_once_with({'name': 'handshake-success'})
        handler.submit.assert_not_called()
        self.assertIn(submission.pk, judges.node_map)


class RemoteJudgeAdminTests(TestCase):
    def setUp(self):
        self.model_admin = JudgeAdmin(Judge, admin.site)
        self.model_admin.message_user = Mock()
        self.request = RequestFactory().post('/admin/judge/judge/')
        self.request.user = create_user(username='judgeadmin', is_staff=True, is_superuser=True)

    def test_admin_exposes_type_and_bulk_actions(self):
        self.assertIn('manual_only', self.model_admin.get_form(self.request).base_fields)
        self.assertIn('manual_only', self.model_admin.list_display)
        self.assertIn('manual_only', self.model_admin.list_filter)
        self.assertIn('is_remote', self.model_admin.get_form(self.request).base_fields)
        self.assertIn('is_remote', self.model_admin.list_display)
        self.assertEqual(set(self.model_admin.actions), {'mark_local', 'mark_remote'})

    def test_type_is_readonly_for_online_judge(self):
        judge = Judge.objects.create(name='online', auth_key='key', online=True)
        self.assertNotIn('manual_only', self.model_admin.get_form(self.request, judge).base_fields)
        self.assertIn('is_remote', self.model_admin.get_readonly_fields(self.request, judge))
        self.assertNotIn('is_remote', self.model_admin.get_form(self.request, judge).base_fields)

    def test_bulk_changes_only_selected_offline_judges_in_both_directions(self):
        local = Judge.objects.create(name='local', auth_key='key')
        remote = Judge.objects.create(name='remote', auth_key='key', is_remote=True)
        online = Judge.objects.create(name='online', auth_key='key', online=True)
        untouched = Judge.objects.create(name='untouched', auth_key='key')
        selected = Judge.objects.filter(pk__in=[local.pk, remote.pk, online.pk])
        self.model_admin.mark_remote(self.request, selected)
        for judge, expected in ((local, True), (remote, True), (online, False), (untouched, False)):
            judge.refresh_from_db()
            self.assertEqual(judge.is_remote, expected)
        self.assertEqual(self.model_admin.message_user.call_count, 2)
        self.model_admin.mark_local(self.request, selected)
        self.assertFalse(Judge.objects.filter(is_remote=True).exists())


class RemoteJudgeMigrationTests(TransactionTestCase):
    def test_upgrade_marks_existing_judges_local_and_preserves_authentication(self):
        judge = Judge.objects.create(name='existing-judge', auth_key='unchanged-key', online=True, is_remote=True)
        replay_remote_migration('0259_judge_is_remote')
        judge.refresh_from_db()
        self.assertFalse(judge.is_remote)
        self.assertEqual(judge.auth_key, 'unchanged-key')
        self.assertTrue(judge.online)

    def test_manual_only_upgrade_keeps_existing_remote_automatic(self):
        before = [('judge', '0299_raise_problem_memory_limit')]
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        try:
            executor.migrate(before)
            old_judge = executor.loader.project_state(before).apps.get_model('judge', 'Judge')
            old_judge.objects.create(name='existing-judge', auth_key='unchanged-key', online=True, is_remote=True)
        finally:
            executor = MigrationExecutor(connection)
            executor.migrate(latest)
        judge = Judge.objects.get(name='existing-judge')
        self.assertTrue(judge.is_remote)
        self.assertFalse(judge.manual_only)
        self.assertEqual(judge.auth_key, 'unchanged-key')
        self.assertTrue(judge.online)
