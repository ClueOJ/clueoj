from datetime import datetime
from threading import Event
from unittest.mock import Mock, patch
from uuid import UUID

import pytz
from django.db import connection, transaction
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from judge.bridge import usage_spool
from judge.bridge.judge_handler import JudgeHandler
from judge.models import Language, Submission, SubmissionTestCase
from judge.models.tests.util import create_organization, create_problem, create_user


@override_settings(JUDGING_USAGE_TIME_ZONE='Asia/Ho_Chi_Minh')
class JudgingUsageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = create_user('usage-user')
        cls.org = create_organization('usage-org')
        cls.other_org = create_organization('other-org')
        cls.problem = create_problem('usage-problem')
        cls.problem.organizations.add(cls.other_org, cls.org)
        cls.language = Language.objects.create(key='USAGE', name='Usage', short_name='Usage', common_name='Usage')

    def setUp(self):
        self.sub = Submission.objects.create(user=self.user.profile, problem=self.problem, language=self.language)
        self.handler = self.assigned()
        self.emit = Mock()
        for p in (patch.object(usage_spool, 'ENABLED', True), patch.object(usage_spool, 'emit', self.emit),
                  patch('judge.bridge.judge_handler.event.post')):
            p.start()
            self.addCleanup(p.stop)

    def assigned(self):
        handler = object.__new__(JudgeHandler)
        handler._working = self.sub.pk
        handler._pending_usage = None
        handler.name = 'test-judge'
        handler.judge = None
        handler.judge_address = None
        handler.client_address = ('127.0.0.1', 9999)
        handler.batch_id = None
        handler.in_batch = False
        handler.update_counter = {}
        handler._post_update_submission = Mock()
        handler._refresh_cumulative_profile = Mock()
        handler.judges = Mock()
        handler._stop_ping = Event()
        handler._no_response_job = None
        handler._disconnected = Mock()
        return handler

    def send(self, name, rollback=False, **data):
        packet = {'submission-id': self.sub.pk, 'name': name, **data}
        method = getattr(self.handler, 'on_' + name.replace('-', '_'))
        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            self.handler._handle_submission_packet(method, packet)
            if rollback:
                transaction.set_rollback(True)

    def ack(self, **data):
        self.send('submission-acknowledged', **data)
        return self.handler._pending_usage

    def submit_case(self, seconds, rollback=False):
        self.send('test-case', rollback=rollback, cases=[{
            'position': 1, 'time': seconds, 'status': 0, 'memory': 100,
            'points': 1, 'total-points': 1, 'output': '',
        }])

    def test_owner_is_part_of_ack_lock_and_release_issues_no_sql(self):
        with CaptureQueriesContext(connection) as queries:
            usage = self.ack()
            self.send('grading-begin', pretested=False)
            self.submit_case(1.125)
        sql = [q['sql'].lower() for q in queries]
        owners = [q for q in sql if 'judge_problem_organizations' in q]
        self.assertEqual(len(owners), 1)
        self.assertIn('for update', owners[0])
        self.assertNotIn('judge_organization', owners[0])
        self.assertFalse(any('judge_judgingusagedaily' in q for q in sql))
        self.assertIs(self.ack(), usage)
        self.assertFalse(usage.begin())
        with self.assertNumQueries(0):
            usage.record([{'position': i, 'time': t} for i, t in enumerate(
                [99, -1, float('inf'), float('nan'), 0.25], 1)])
            self.handler._finish_usage()
            self.handler._finish_usage()
        self.emit.assert_called_once_with((usage.attempt_id, usage.usage_date.isoformat(),
                                           self.org.pk, 'normal', 1375000))

    def test_rollback_rejects_ack_cases_and_terminal_packet(self):
        self.assertIsNone(self.ack(rollback=True))
        usage = self.ack()
        self.send('grading-begin', pretested=False, rollback=True)
        self.assertFalse(usage.started)
        self.send('grading-begin', pretested=False)
        self.submit_case(15, rollback=True)
        self.send('submission-terminated', rollback=True)
        self.emit.assert_not_called()
        self.handler.judges.on_judge_free.assert_not_called()
        self.assertEqual(usage.seconds, 0)
        self.submit_case(0.125)
        self.send('submission-terminated')
        self.assertEqual(self.emit.call_args.args[0][-1], 125000)

    def test_rejudges_get_new_ids_and_preserve_day_and_owner_at_ack(self):
        with patch('judge.utils.judging_usage.timezone.now',
                   return_value=pytz.UTC.localize(datetime(2026, 12, 31, 16, 59))):
            self.ack()
        self.problem.organizations.remove(self.org)
        now = pytz.UTC.localize(datetime(2026, 12, 31, 17, 1))
        with patch('judge.utils.judging_usage.timezone.now', return_value=now):
            self.send('grading-begin', pretested=False)
            self.submit_case(3)
            self.send('submission-terminated')
            for seconds in (0, 7.25):
                Submission.objects.filter(pk=self.sub.pk).update(status='QU', rejudged_date=now)
                self.handler = self.assigned()
                self.ack()
                self.send('grading-begin', pretested=False)
                self.submit_case(seconds)
                self.send('submission-terminated')
        rows = [call.args[0] for call in self.emit.call_args_list]
        self.assertEqual(len({UUID(row[0]) for row in rows}), 3)
        self.assertEqual([row[1:] for row in rows], [
            ('2026-12-31', self.org.pk, 'normal', 3000000),
            ('2027-01-01', self.other_org.pk, 'rejudge', 0),
            ('2027-01-01', self.other_org.pk, 'rejudge', 7250000),
        ])

    def test_compile_error_without_owner_and_no_duplicate_after_disconnect(self):
        self.problem.organizations.clear()
        self.ack()
        self.send('compile-error', log='compile error')
        self.handler._finish_usage()
        self.emit.assert_called_once()
        self.assertEqual(self.emit.call_args.args[0][2:], (0, 'normal', 0))

    def test_no_ack_means_no_attempt(self):
        self.send('submission-terminated')
        self.emit.assert_not_called()

    def test_internal_error_keeps_committed_cases(self):
        self.ack()
        self.send('grading-begin', pretested=False)
        self.submit_case(0.1875)
        with self.assertLogs('judge.bridge', level='ERROR'):
            self.send('internal-error', message='synthetic failure')
        self.emit.assert_called_once()
        self.assertEqual(self.emit.call_args.args[0][-1], 187500)

    def test_grading_end_emits_once_without_legacy_sql(self):
        self.ack()
        self.send('grading-begin', pretested=False)
        self.submit_case(0.3125)
        with CaptureQueriesContext(connection) as queries:
            self.send('grading-end')
            self.send('grading-end')
        self.assertFalse(any('judge_judgingusagedaily' in q['sql'].lower() for q in queries))
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, 'D')
        self.emit.assert_called_once()
        self.assertEqual(self.emit.call_args.args[0][-1], 312500)

    def test_partial_usage_survives_duplicate_begin_and_disconnect(self):
        self.ack()
        self.send('grading-begin', pretested=False)
        self.submit_case(2.5)
        self.send('grading-begin', pretested=False)
        self.assertEqual(SubmissionTestCase.objects.filter(submission=self.sub).count(), 1)
        with self.assertLogs('judge.bridge', level='ERROR'):
            self.handler.on_disconnect()
        self.emit.assert_called_once()
        self.assertEqual(self.emit.call_args.args[0][-1], 2500000)

    def test_terminal_accounting_precedes_next_dispatch(self):
        self.ack()
        self.send('grading-begin', pretested=False)
        self.submit_case(7)

        def dispatch_next(*args):
            self.emit.assert_called_once()
            self.assertEqual(self.emit.call_args.args[0][-1], 7000000)
            self.handler._pending_usage = None
            self.handler._working = self.sub.pk + 1
            return True

        self.handler.judges.on_judge_free.side_effect = dispatch_next
        self.send('submission-terminated')
        self.handler.judges.on_judge_free.assert_called_once_with(self.handler, self.sub.pk)

    @patch('judge.bridge.judge_handler.threading.Timer')
    def test_remote_preparation_retry_rotates_attempt_and_ignores_stale_packets(self, timer):
        Submission.objects.filter(pk=self.sub.pk).update(batch_scoring={'dispatch_id': 'first'})
        self.handler._dispatch_id = 'first'
        self.handler._remote_run = {'sha256': 'digest'}
        self.handler._remote_preparing = True
        self.handler._retry_request = ('problem',)
        self.ack(**{'dispatch-id': 'first'})
        with self.assertLogs('judge.bridge', level='WARNING'):
            self.send('problem-data-unavailable', sha256='digest', **{'dispatch-id': 'first'})
        self.handler.judges.defer.assert_called_once()
        self.sub.refresh_from_db()
        token = self.sub.batch_scoring['dispatch_id']
        self.handler = self.assigned()
        self.handler._dispatch_id = token
        self.handler._remote_run = {'sha256': 'digest'}
        self.handler._remote_preparing = True
        self.assertIsNone(self.ack(**{'dispatch-id': 'first'}))
        self.ack(**{'dispatch-id': token})
        self.send('problem-data-prepared', sha256='digest', **{'dispatch-id': token})
        self.send('compile-error', log='error', **{'dispatch-id': token})
        rows = [call.args[0] for call in self.emit.call_args_list]
        self.assertEqual([row[-2:] for row in rows], [('normal', 0), ('normal', 0)])
        self.assertNotEqual(rows[0][0], rows[1][0])

    @patch.object(usage_spool, 'ENABLED', False)
    def test_without_export_no_owner_query_and_duplicate_begin_still_protected(self):
        with CaptureQueriesContext(connection) as queries:
            self.ack()
        self.assertFalse(any('judge_problem_organizations' in q['sql'] for q in queries))
        self.send('grading-begin', pretested=False)
        self.submit_case(1)
        self.send('grading-begin', pretested=False)
        self.assertTrue(SubmissionTestCase.objects.filter(submission=self.sub).exists())
        self.send('submission-terminated')
        self.emit.assert_not_called()
