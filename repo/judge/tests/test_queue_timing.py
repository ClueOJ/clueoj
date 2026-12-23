import queue
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from judge.bridge import queue_timing as timing


class TimingTests(unittest.TestCase):
    def setUp(self):
        for name, value in (('_events', queue.Queue(1)), ('_thread', object()), ('_dropped', 0)):
            p = patch.object(timing, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.row = dict(date=datetime.fromtimestamp(1000, timezone.utc), rejudged_date=None,
                        batch_scoring=dict(dispatch_id='dispatch', streak=dict(kind='initial', eligible=False)))

    def run_info(self):
        return timing.initial(self.row, 'test', 1, 1.5)

    def test_rejudge_and_unknown_are_never_counted(self):
        self.assertIsNotNone(self.run_info())
        self.row['rejudged_date'] = self.row['date']
        self.assertIsNone(self.run_info())
        self.row['rejudged_date'] = None
        self.row['batch_scoring']['streak']['kind'] = 'rejudge'
        self.assertIsNone(self.run_info())
        self.row['batch_scoring'].pop('streak')
        self.assertIsNone(self.run_info())

    def test_committed_sample_uses_packet_times_and_is_emitted_once(self):
        run = self.run_info()
        run.started(2)
        run.started(2.2)
        with patch.object(timing.time, 'monotonic', return_value=4), \
                patch.object(timing.time, 'time', return_value=1004):
            run.complete(3.5)
            run.complete(3.7)
        self.assertEqual(timing._events.get_nowait(), (1004, 'test', 500, 500, 1500, 4000, 2000))
        self.assertEqual(timing._dropped, 0)
        self.assertTrue(timing._events.empty())

    def test_no_begin_does_not_fake_zero_and_full_queue_does_not_block(self):
        self.run_info().complete(4)
        self.run_info().complete(4)
        self.assertEqual(timing._dropped, 1)
        row = timing._events.get_nowait()
        self.assertEqual(row[2:5], (500, None, None))
        self.assertIsNone(row[-1])

    def test_spool_expiration_and_monotone_sequence_on_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'timing.sqlite3'
            with closing(timing._open(path, 100)) as db:
                timing._events.put_nowait((1, 'test', 100, None, None, 1200, None))
                self.assertEqual(timing._flush(db, 0), 0)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM timing').fetchone(), (0,))
            with closing(timing._open(path, 200)) as db:
                self.run_info().complete(5)
                self.assertEqual(timing._flush(db, 0), 0)
                self.assertEqual(db.execute('SELECT seq FROM timing').fetchone(), (2,))
                self.assertEqual(db.execute('SELECT first_ts FROM heartbeat').fetchone(), (100,))


class BridgeLifecycleTests(unittest.TestCase):
    def test_validated_packet_callbacks_follow_commit_and_are_bound_to_the_original_attempt(self):
        from judge.bridge.judge_handler import JudgeHandler
        handler = object.__new__(JudgeHandler)
        handler._working = 1
        handler._current_score_run = Mock(return_value=True)
        handler._timing = run = Mock()
        delivered = Mock()
        callbacks = []
        with patch('judge.bridge.judge_handler.Submission'), patch('judge.utils.test_data_lock.locked_problem'), \
                patch('judge.bridge.judge_handler.db.transaction.on_commit', side_effect=callbacks.append):
            for event in ('submission-acknowledged', 'test-case-status', 'problem-data-unavailable'):
                handler._handle_submission_packet(delivered, {'submission-id': 1, 'name': event})
            self.assertEqual(callbacks, [])
            handler._handle_submission_packet(delivered, {'submission-id': 1, 'name': 'grading-begin'})
            run.started.assert_not_called()
            callbacks.pop()()
            run.started.assert_called_once()
            handler._handle_submission_packet(delivered, {'submission-id': 1, 'name': 'grading-end'})
            run.complete.assert_not_called()
            handler._timing = Mock()
            callbacks.pop()()
            run.complete.assert_called_once()
            handler._timing.complete.assert_not_called()
            handler._current_score_run.return_value = False
            handler._handle_submission_packet(delivered, {'submission-id': 2, 'name': 'grading-end'})
            self.assertEqual(callbacks, [])

    def test_duplicate_and_deferred_dispatch_preserve_intake_and_abort_cleans_up(self):
        from judge.bridge.judge_list import JudgeList
        judges = JudgeList()
        args = (4, 'problem', 'PY3', 'source', None, 1, [])
        judges.judge(*args, dispatch_id='a', received=11)
        judges.judge(*args, dispatch_id='a', received=12)
        self.assertEqual(judges.arrivals[4], 11)
        queued = judges.node_map.pop(4)
        judges.queue.remove(queued)
        judge = Mock(_retry_request=args)
        judge.get_current_submission.return_value = 4
        judges.submission_map[4] = judge
        judges.defer(judge, 4, 'retry')
        self.assertEqual(judges.arrivals[4], 11)
        self.assertEqual(judges.dispatch_ids[4], 'retry')
        judges.abort(4)
        self.assertNotIn(4, judges.arrivals)
