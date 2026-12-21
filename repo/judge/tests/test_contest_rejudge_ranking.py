from unittest.mock import Mock, patch

from django.core.cache import cache
from django.db import OperationalError, connection, transaction
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone
from lxml import html

from judge.bridge.judge_handler import JudgeHandler
from judge.judgeapi import abort_submission
from judge.models import ContestSubmission, Language, Submission, SubmissionTestCase
from judge.models.tests.util import create_contest, create_contest_participation, create_contest_problem, \
    create_problem, create_user
from judge.views.contests import base_contest_frozen_ranking_queryset, base_contest_ranking_queryset


@override_settings(VNOJ_IGNORED_ORGANIZATION_SUBDOMAINS=['testserver'])
class ContestRejudgeRankingTest(TransactionTestCase):
    def setUp(self):
        self.profile = create_user('rejudge-ranking-user').profile
        self.problem = create_problem('rejudge-ranking-problem', partial=True)
        self.language = Language.objects.create(key='RANK', name='Rank', short_name='Rank', common_name='Rank')
        self.contest = create_contest('rejudge_ranking', format_name='vnoj', is_visible=True,
                                      scoreboard_cache_timeout=120)
        self.contest_problem = create_contest_problem(contest=self.contest, problem=self.problem, points=100)
        self.participation = create_contest_participation(contest=self.contest, user=self.profile)

    def submission(self, points, **kwargs):
        submission = Submission.objects.create(user=self.profile, problem=self.problem, language=self.language,
                                               status='D', result='AC', case_points=points, case_total=100, **kwargs)
        ContestSubmission.objects.create(submission=submission, problem=self.contest_problem,
                                         participation=self.participation)
        submission.update_contest()
        return submission

    def ranking_total(self):
        response = self.client.get(reverse('contest_ranking', args=[self.contest.key]), {'raw': ''})
        self.assertEqual(response.status_code, 200)
        tree = html.fromstring(response.content)
        total, = tree.xpath('//td[@class="user-points"]/a/text()')
        return float(total)

    def handler(self):
        handler = object.__new__(JudgeHandler)
        handler.name = 'rank-judge'
        handler.judge_address = None
        handler._dispatch_id = None
        handler._free_self = Mock()
        handler._post_update_submission = Mock()
        return handler

    def start_rejudge(self, submission, handler):
        Submission.objects.filter(pk=submission.pk).update(status='G', result=None, case_points=0, case_total=0,
                                                           rejudged_date=timezone.now())
        handler._working = submission.pk

    def test_ranking_counts_submissions_and_uses_zero_for_empty_participation(self):
        contestant = create_user('rank-count-contestant').profile
        participation = create_contest_participation(contest=self.contest, user=contestant)
        submission = Submission.objects.create(user=contestant, problem=self.problem, language=self.language)
        ContestSubmission.objects.create(submission=submission, problem=self.contest_problem,
                                         participation=participation)

        for ranking in (base_contest_ranking_queryset, base_contest_frozen_ranking_queryset):
            with self.subTest(ranking=ranking.__name__):
                rows = ranking(self.contest).values_list('pk', 'submission_count')
                self.assertEqual(list(rows), [(participation.pk, 1), (self.participation.pk, 0)])

    @patch('judge.bridge.judge_handler.event.post')
    def test_failed_rejudge_replaces_previous_best_result(self, post):
        self.submission(35)
        handler = self.handler()
        for method, name, result, details in (
                (handler.on_compile_error, 'compile-error', 'CE', {'log': 'compile failed'}),
                (handler.on_internal_error, 'internal-error', 'IE', {'message': 'judge failed'}),
                (handler.on_submission_terminated, 'submission-terminated', 'AB', {})):
            with self.subTest(result=result):
                sub = self.submission(100)
                self.participation.refresh_from_db()
                self.assertEqual(self.participation.score, 100)
                self.start_rejudge(sub, handler)
                packet = {'name': name, 'submission-id': sub.pk, **details}
                with patch('judge.bridge.judge_handler.logger'):
                    handler._handle_submission_packet(method, packet)
                sub.refresh_from_db()
                self.assertEqual(sub.status, result)
                self.assertEqual(sub.contest.points, 0)
                self.participation.refresh_from_db()
                self.assertEqual(self.participation.score, 35)

    @patch('judge.bridge.judge_handler.event.post')
    def test_successful_rejudge_updates_cached_ranking_after_commit(self, post):
        cache.clear()
        sub = self.submission(100)
        self.assertEqual(self.ranking_total(), 100)
        handler = self.handler()
        self.start_rejudge(sub, handler)
        SubmissionTestCase.objects.create(submission=sub, case=1, status='WA', points=25, total=100)
        packet = {'name': 'grading-end', 'submission-id': sub.pk}
        with transaction.atomic():
            handler._handle_submission_packet(handler.on_grading_end, packet)
            self.assertEqual(self.ranking_total(), 100)
        self.assertEqual(self.ranking_total(), 25)

    @patch('judge.judgeapi.judge_request', return_value={'judge-aborted': False})
    @patch('judge.judgeapi.event.post')
    def test_aborting_a_queued_rejudge_clears_previous_score(self, post, request):
        sub = self.submission(100)
        Submission.objects.filter(pk=sub.pk).update(status='QU', result=None, case_points=0, case_total=0,
                                                    rejudged_date=timezone.now())
        sub.refresh_from_db()
        abort_submission(sub)
        sub.refresh_from_db()
        self.assertEqual((sub.status, sub.contest.points), ('AB', 0))
        self.participation.refresh_from_db()
        self.assertEqual(self.participation.score, 0)

    def test_old_completion_leaves_points_in_place_if_new_rejudge_is_already_running(self):
        sub = self.submission(100)
        Submission.objects.filter(pk=sub.pk).update(status='G', case_points=0, case_total=0)
        sub.update_contest(terminal_only=True)
        self.assertEqual(sub.contest.points, 100)
        self.participation.refresh_from_db()
        self.assertEqual(self.participation.score, 100)


class ContestRankingLockTest(TransactionTestCase):
    @skipUnlessDBFeature('has_select_for_update_nowait')
    def test_recompute_locks_ranking_row_before_calculating_scores(self):
        contest = create_contest('rank_lock')
        participation = create_contest_participation(contest=contest, user=create_user('rank_lock_user').profile)
        writer = connection.copy()
        self.addCleanup(writer.close)
        writer.set_autocommit(False)
        update = participation.contest.format.update_participation

        def check_lock_and_score(current):
            with writer.cursor() as cursor, self.assertRaises(OperationalError):
                cursor.execute('SELECT id FROM judge_contestparticipation WHERE id = %s FOR UPDATE NOWAIT',
                               [current.pk])
            writer.rollback()
            update(current)

        with patch.object(participation.contest.format, 'update_participation', side_effect=check_lock_and_score):
            participation.recompute_results()
