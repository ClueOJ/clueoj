"""Frozen OJ scores at dispatch and first offline reveal."""
import io
import uuid
from datetime import timedelta
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from judge.models import (ContestProblem, ExamOfflineSubmission, ExternalSubmission, Submission, SubmissionTestCase,
                          StreakContribution, StreakDay, StreakEvent, StreakProgress, StreakSummary)
from judge.models.tests import test_streaks as legacy
from judge.models.tests.util import CommonDataMixin, create_contest
from judge.tasks.streaks import drain_streak_work
from judge.utils.streaks import prepare_streak_run, record_completion, streak_day


@override_settings(STREAKS_ENABLED=True, STREAKS_BEST_ENABLED=True)
class StreakBestTests(legacy.AchievementMixin, CommonDataMixin, TestCase):
    start_offline = legacy.OfflineStreakRevealTests.start_offline
    offline_submission = legacy.OfflineStreakRevealTests.offline_submission
    reveal = legacy.OfflineStreakRevealTests.reveal

    def test_dispatch_is_the_only_baseline(self):
        self.earn(40)
        slow, fast = self.new(1), self.new(2)
        self.finish(fast, 90)
        self.finish(slow, 60)
        self.earn(90, 3)
        drain_streak_work.run()
        self.assertEqual(self.days(), [streak_day(self.base + timedelta(days=i)) for i in range(3)])
        self.assertEqual(StreakSummary.objects.get().longest, 3)
        self.assertEqual(StreakContribution.objects.get(submission_id=slow.pk).previous_points, 40)
        self.assertFalse(StreakProgress.objects.exists())
        self.assertFalse(StreakEvent.objects.exists())

    def test_rejudge_impacts_future_baselines_only(self):
        first = self.earn(90)
        frozen = self.new(1)
        first.batch_scoring['streak'] = prepare_streak_run(first, self.problem, initial=False)
        self.finish(first, 50)
        self.finish(frozen, 55)
        self.earn(60, 2)
        self.assertEqual(self.days(), [streak_day(first.date), streak_day(self.base + timedelta(days=2))])

    def test_empty_and_duplicate_callback(self):
        sub = self.finish(self.new(), 0)
        sub.refresh_from_db()
        sub.points = 80
        with transaction.atomic():
            record_completion(sub)
        self.assertFalse(StreakContribution.objects.exists())
        self.assertFalse(StreakEvent.objects.exists())
        self.assertNotIn('best', sub.batch_scoring['streak'])

    def test_active_contest_is_included_blind_is_not(self):
        live = create_contest(key='best_live', end_time=timezone.now() + timedelta(hours=1))
        blind = create_contest(key='best_blind', offline_mode=True)
        self.finish(self.new(contest_object=live), 60)
        self.finish(self.new(contest_object=blind), 90)
        self.earn(50, 1)
        self.earn(70, 2)
        self.assertEqual(list(StreakContribution.objects.order_by('id').values_list('points', flat=True)), [60, 70])

    def test_active_contest_with_public_problem_ignores_both_stored_flags(self):
        contest = create_contest(key='public_best', offline_mode=True, has_hidden_subtasks=True)
        ContestProblem.objects.bulk_create([ContestProblem(contest=contest, problem=self.problem, order=1, points=100)])
        self.earn(70, contest_object=contest)
        self.earn(60, 1)
        self.earn(80, 2)
        self.assertEqual(list(StreakContribution.objects.order_by('id').values_list('points', flat=True)), [70, 80])

    def test_cumulative_contest_uses_component_maxima(self):
        live = create_contest(key='best_sub', end_time=timezone.now() + timedelta(hours=1))
        self.cumulative()
        self.finish(self.new(contest_object=live), 40, (40, 0))
        self.finish(self.new(1), 40, (0, 40))
        self.finish(self.new(2), 50, (30, 20))
        self.assertEqual(list(StreakContribution.objects.order_by('id').values_list('points', flat=True)), [40, 80])

    def test_rounded_component_is_kept_and_revision_is_checked(self):
        self.cumulative(totals=(1000000, 1000000))
        self.finish(self.new(), 0, (6, 0))
        self.assertFalse(StreakContribution.objects.exists())
        self.finish(self.new(1), 0, (0, 6))
        self.finish(self.new(2), 10, (40,))
        sub = self.new(3)
        sub.batch_scoring['cumulative_revision'] = 0
        self.finish(sub, 100, (1000000, 1000000))
        self.assertEqual(float(StreakContribution.objects.get().points), .001)

    def test_only_full_and_public(self):
        pre = self.new()
        pre.batch_scoring['pretests'] = [1]
        self.finish(pre, 90, pretested=True)
        self.finish(self.new(1), 50, pretested=True)
        sub = self.new(2)
        self.problem.is_public = False
        self.problem.save(update_fields=['is_public'])
        self.finish(sub, 100)
        self.assertEqual(StreakContribution.objects.get().points, 50)

    def test_hidden_attempt_does_not_raise_best_or_leak(self):
        attempt = self.start_offline()
        hidden = self.offline_submission(attempt, 40)
        self.assertFalse(StreakContribution.objects.exists())
        self.earn(30, 1)
        self.earn(60, 2)
        self.reveal(attempt, self.base + timedelta(days=3))
        self.assertEqual(StreakContribution.objects.count(), 2)
        self.assertIsNone(ExamOfflineSubmission.objects.get(submission=hidden).streak_result)

    def test_offline_original_result_and_late_callback(self):
        attempt = self.start_offline()
        early = self.offline_submission(attempt, 40)
        late = self.offline_submission(attempt)
        early.batch_scoring['streak'] = prepare_streak_run(early, self.problem, initial=False)
        self.finish(early, 5)
        self.earn(30, 1)
        opened = self.base + timedelta(days=2)
        self.reveal(attempt, opened)
        self.earn(90, 3)
        late.refresh_from_db()
        self.finish(late, 60)
        self.reveal(attempt, opened + timedelta(days=2))
        drain_streak_work.run()
        self.assertEqual(list(StreakContribution.objects.filter(day=streak_day(opened)).order_by('id')
                              .values_list('points', flat=True)), [40, 60])
        self.assertIsNone(attempt.problems.get().streak_state)

    def test_offline_two_late_vectors_round_together(self):
        self.cumulative(totals=(1000000, 1000000))
        attempt = self.start_offline()
        a, b = self.offline_submission(attempt), self.offline_submission(attempt)
        opened = self.base + timedelta(days=2)
        self.reveal(attempt, opened)
        self.finish(a, 0, (6, 0))
        self.assertFalse(StreakContribution.objects.exists())
        self.finish(b, 0, (0, 6))
        drain_streak_work.run()
        self.assertEqual(self.days(), [streak_day(opened)])
        self.assertIsNone(attempt.problems.get().streak_state)

    def test_worker_retry_and_pending_visibility(self):
        self.finish(self.new(), 50)
        url = reverse('user_streaks', args=[self.users['normal'].username])
        self.assertTrue(self.client.get(url).context['pending'])
        with patch('judge.utils.streaks._add_day', side_effect=RuntimeError('retry')):
            drain_streak_work.run()
        self.assertGreater(StreakContribution.objects.get().day_due_at, timezone.now())
        with patch('django.utils.timezone.now', return_value=timezone.now() + timedelta(minutes=1)):
            drain_streak_work.run()
        self.assertFalse(self.client.get(url).context['pending'])
        self.assertEqual(len(self.days()), 1)

    @patch('judge.external_judge._finish_submission_updates')
    def test_external_completion(self, finished):
        from judge.external_judge import finalize_external_submission
        sub = self.new()
        ext = ExternalSubmission.objects.create(submission=sub, pcd_submission_id=uuid.uuid4())
        with patch('judge.external_judge.get_external_status_canonical', return_value='AC'):
            for _ in range(2):
                finalize_external_submission(sub, ext, {})
        self.assertEqual(StreakContribution.objects.get().points, 100)
        self.assertFalse(StreakEvent.objects.exists())

    def test_offline_abort_prunes_without_awarding(self):
        from judge.utils.streak_best import prune_waiting_results
        attempt = self.start_offline()
        late = self.offline_submission(attempt)
        self.reveal(attempt, self.base + timedelta(days=2))
        Submission.objects.filter(pk=late.pk).update(status='AB')
        prune_waiting_results(10)
        self.assertIsNone(attempt.problems.get().streak_state)
        self.assertFalse(StreakContribution.objects.exists())

    def test_migration_dry_run_handoff_and_retry(self):
        with self.settings(STREAKS_BEST_ENABLED=False):
            attempt = self.start_offline()
            sub = self.offline_submission(attempt, 40)

        def run(*args):
            call_command('prepare_streak_best', '--user', str(self.profile.pk), *args, stdout=io.StringIO())

        run()
        self.assertTrue(StreakEvent.objects.get().pending)
        run('--apply')
        run('--apply')
        self.assertFalse(StreakEvent.objects.get().pending)
        self.earn(60, 1)
        self.reveal(attempt, self.base + timedelta(days=2))
        drain_streak_work.run()
        self.assertFalse(StreakContribution.objects.filter(submission_id=sub.pk).exists())
        self.assertEqual(len(self.days()), 1)

    def test_cutover_reports_inactive_flags_and_still_blocks_inflight(self):
        sub = self.new()
        with self.assertRaisesRegex(CommandError, 'outstanding'):
            call_command('prepare_streak_best', '--all')
        self.finish(sub, 0)
        blind = create_contest(key='blind_blocker', has_hidden_subtasks=True)
        # Pre-policy configuration, impossible to add through the contest forms.
        ContestProblem.objects.bulk_create([ContestProblem(contest=blind, problem=self.problem, order=1, points=100)])
        output = io.StringIO()
        call_command('prepare_streak_best', '--all', stdout=output)
        self.assertIn('Inactive result settings on public-problem contests: 1', output.getvalue())
        self.assertIn('Dry run', output.getvalue())

    @patch('judge.judgeapi._send_submission', return_value=True)
    def test_judgeapi_snapshot_then_rollback(self, send):
        from judge.judgeapi import judge_submission
        self.earn(35)
        sub = Submission.objects.create(user=self.profile, problem=self.problem, language=self.language)
        judge_submission(sub)
        sub.refresh_from_db()
        self.assertEqual(sub.batch_scoring['streak']['best'], '35.000')
        with self.assertRaises(RuntimeError), transaction.atomic():
            self.finish(sub, 40)
            raise RuntimeError('rollback')
        sub.refresh_from_db()
        self.assertEqual(sub.batch_scoring['streak']['best'], '35.000')
        self.assertFalse(StreakContribution.objects.filter(submission_id=sub.pk).exists())
        with self.settings(STREAKS_BEST_ENABLED=False):
            self.finish(sub, 40)
        self.assertTrue(StreakContribution.objects.filter(submission_id=sub.pk).exists())

    def test_no_ledger_queries_for_non_improvement(self):
        self.earn(60)
        with CaptureQueriesContext(connection) as queries:
            self.finish(self.new(1), 10)
        for query in queries:
            self.assertNotIn('judge_streakprogress', query['sql'].lower())
            self.assertNotIn('judge_streakevent', query['sql'].lower())
            self.assertNotIn('judge_streakcontribution', query['sql'].lower())

    def test_dispatch_best_matches_cumulative_reference(self):
        from judge.utils.subtask_scoring import cumulative_breakdown
        self.cumulative()
        for vector in [(1, 40), (32, 0), (48,), (25, 45), (5, 120)]:
            self.finish(self.new(), 10, vector)
        expected = cumulative_breakdown(self.profile.pk, self.problem)
        with CaptureQueriesContext(connection) as queries:
            snapshot = self.new().batch_scoring['streak']
        self.assertEqual(snapshot['best'], {str(s['batch']): s['points'] for s in expected['subtasks']})
        self.assertEqual(sum('judge_submissionbatchresult' in q['sql'] for q in queries), 1)

    @patch('judge.judgeapi._send_submission', return_value=True)
    def test_offline_first_dispatch_after_reveal(self, send):
        from judge.judgeapi import judge_submission
        from judge.utils.exam_offline import link_submission
        attempt = self.start_offline()
        sub = Submission.objects.create(user=self.profile, problem=self.problem, language=self.language,
                                        status='P', offline_hidden=True)
        sub.date = self.base
        sub.save(update_fields=['date'])
        link_submission(attempt.problems.get(), sub)
        opened = self.base + timedelta(days=1)
        self.reveal(attempt, opened)
        self.earn(90, 2)
        sub.refresh_from_db()
        judge_submission(sub, storage_claimed=True)
        sub.refresh_from_db()
        self.assertTrue(sub.batch_scoring['streak']['offline'])
        self.finish(sub, 40)
        self.assertEqual(StreakContribution.objects.get(submission_id=sub.pk).day, streak_day(opened))

    def test_cohort_and_changed_configuration(self):
        with self.settings(STREAKS_BEST_USERS={self.profile.pk + 1}):
            self.earn(10)
        self.assertEqual(StreakProgress.objects.count(), 1)
        sub = self.new(1)
        self.cumulative()
        self.finish(sub, 60, (40, 20))
        self.assertEqual(StreakContribution.objects.count(), 1)

    def test_frozen_score_is_not_recomputed_after_deletion(self):
        first = self.earn(90)
        slow = self.new(1)
        first.delete()
        self.finish(slow, 40)
        self.earn(50, 2)
        self.assertEqual(len(self.days()), 2)
        self.assertEqual(StreakContribution.objects.order_by('pk').last().previous_points, 40)


@override_settings(STREAKS_ENABLED=True, STREAKS_BEST_ENABLED=True)
class StreakBestRaceTests(TransactionTestCase):
    fixtures = ['language_all.json']
    offline_fixture = legacy.StreakConcurrencyTests.offline_fixture
    race = legacy.StreakConcurrencyTests.race

    @patch('judge.tasks.exam_offline.refresh_offline_progress.delay')
    def test_duplicate_reveal_and_worker(self, enqueue):
        from judge.utils.exam_offline import reveal_attempt
        profile, problem, attempt, sub = self.offline_fixture()
        self.race(lambda: reveal_attempt(profile.pk, attempt.pk), lambda: reveal_attempt(profile.pk, attempt.pk))
        self.race(drain_streak_work.run, drain_streak_work.run)
        self.assertEqual(StreakDay.objects.count(), 1)
        self.assertEqual(StreakContribution.objects.get().submission_id, sub.pk)

    @patch('judge.tasks.exam_offline.refresh_offline_progress.delay')
    @patch('judge.bridge.judge_handler.event.post')
    @patch('judge.bridge.judge_handler.finished_submission')
    def test_bridge_and_reveal(self, finished, post, enqueue):
        from judge.bridge.judge_handler import JudgeHandler
        from judge.utils.exam_offline import reveal_attempt
        profile, problem, attempt, sub = self.offline_fixture(completed=False)
        SubmissionTestCase.objects.create(submission=sub, case=1, batch=None,
                                          status='WA', points=40, total=100, time=0, memory=0)
        handler = object.__new__(JudgeHandler)
        handler.name, handler._working = 'streak-race', sub.pk
        handler._dispatch_id = sub.batch_scoring['dispatch_id']
        handler._free_self = handler._post_update_submission = handler._update_scoring_stats = Mock()
        handler._make_json_log = Mock(return_value={})
        self.race(lambda: reveal_attempt(profile.pk, attempt.pk),
                  lambda: handler.on_grading_end({'submission-id': sub.pk}))
        drain_streak_work.run()
        attempt.refresh_from_db()
        self.assertEqual(StreakContribution.objects.get().day, streak_day(attempt.revealed_at))
        self.assertEqual(StreakDay.objects.count(), 1)
        self.assertIsNone(attempt.problems.get().streak_state)
        self.assertFalse(StreakProgress.objects.exists())
