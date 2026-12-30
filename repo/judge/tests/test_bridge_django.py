import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from judge.bridge.judge_handler import JudgeHandler
from judge.judgeapi import _recv_exact


class JudgeHandlerTestCase(unittest.TestCase):
    @patch('judge.bridge.judge_handler.Judge.objects.get')
    def test_handshake_uses_registered_name_for_judge_bans(self, lookup):
        lookup.return_value = SimpleNamespace(name='Judge-A', auth_key='secret', is_blocked=False,
                                              is_disabled=False, manual_only=True)
        handler = object.__new__(JudgeHandler)
        self.assertTrue(handler._authenticate('judge-a', 'secret'))
        self.assertEqual(handler.name, 'Judge-A')
        self.assertTrue(handler.manual_only)

    def make_handler(self):
        handler = object.__new__(JudgeHandler)
        handler.get_related_submission_data = Mock(return_value=SimpleNamespace(
            file_only=False,
            time=1,
            memory=64,
            short_circuit=False,
            pretests_only=False,
            contest_no=False,
            attempt_no=1,
            user_id=1,
            file_size_limit=0,
            batch_scoring={'version': 1, 'default': 'sum', 'full': [
                {'batch': 1, 'count': 2, 'mode': 'min', 'total': 20},
            ], 'pretests': [], 'overrides': {}},
        ))
        handler.send = Mock()
        handler.close = Mock()
        handler._working = False
        handler._no_response_job = None
        handler._stop_ping = Mock()
        handler.name = 'test-judge'
        handler.client_address = ('127.0.0.1', 1)
        handler.judge_address = None
        handler.judges = Mock()
        handler._disconnected = Mock()
        return handler

    def test_disconnect_closes_dead_session_before_remote_retry(self):
        handler = self.make_handler()
        handler._remote_preparing = True
        connection = Mock(connection=object(), in_atomic_block=False)
        connection.is_usable.return_value = False
        operations = Mock()
        operations.attach_mock(connection.close, 'close')
        handler._retry_remote_submission = operations.retry
        with patch('judge.bridge.judge_handler.db.connections', {'default': connection}):
            handler.on_disconnect()

        connection.is_usable.assert_called_once_with()
        self.assertEqual(operations.mock_calls, [call.close(), call.retry(disconnected=True)])
        handler._disconnected.assert_called_once_with()

    def test_disconnect_keeps_healthy_session_for_callback(self):
        handler = self.make_handler()
        connection = Mock(connection=object(), in_atomic_block=False)
        connection.is_usable.return_value = True
        with patch('judge.bridge.judge_handler.db.connections', {'default': connection}):
            handler.on_disconnect()

        connection.is_usable.assert_called_once_with()
        connection.close.assert_not_called()
        handler._disconnected.assert_called_once_with()

    def test_disconnect_skips_health_check_without_an_idle_session(self):
        for session, in_atomic_block in ((None, False), (object(), True)):
            with self.subTest(has_session=session is not None, in_atomic_block=in_atomic_block):
                handler = self.make_handler()
                connection = Mock(connection=session, in_atomic_block=in_atomic_block)
                with patch('judge.bridge.judge_handler.db.connections', {'default': connection}):
                    handler.on_disconnect()

                connection.is_usable.assert_not_called()
                connection.close.assert_not_called()
                handler._disconnected.assert_called_once_with()

    @patch('judge.bridge.judge_handler.threading.Timer')
    def test_scoring_policy_is_optional_metadata_for_legacy_judges(self, timer):
        handler = self.make_handler()
        handler._submit(42, 'problem', 'PY3', 'source')

        # Exercise the JSON boundary. All fields read by old PacketManager
        # implementations, including existing metadata, retain their values.
        packet = json.loads(json.dumps(handler.send.call_args[0][0]))
        policy = packet['meta'].pop('batch-scoring')
        self.assertEqual(policy, handler.get_related_submission_data.return_value.batch_scoring)
        self.assertEqual(packet, {
            'name': 'submission-request', 'submission-id': 42, 'problem-id': 'problem',
            'language': 'PY3', 'source': 'source', 'time-limit': 1, 'memory-limit': 64,
            'short-circuit': False,
            'meta': {'pretests-only': False, 'in-contest': False, 'attempt-no': 1,
                     'user': 1, 'file-only': False, 'file-size-limit': 0},
        })

    @patch('judge.bridge.judge_handler.threading.Timer')
    def test_submit_starts_acknowledgement_watchdog(self, timer):
        handler = self.make_handler()

        handler._submit(42, 'problem', 'PY3', 'source')

        self.assertEqual(timer.call_args[1]['args'], (42,))
        self.assertTrue(timer.return_value.daemon)
        timer.return_value.start.assert_called_once_with()
        self.assertEqual(handler._working, 42)

    @patch('judge.bridge.judge_handler.threading.Timer')
    def test_failed_send_rolls_back_assignment_and_watchdog(self, timer):
        handler = self.make_handler()
        handler.send.side_effect = OSError('socket closed')

        with self.assertRaises(OSError):
            handler._submit(42, 'problem', 'PY3', 'source')

        timer.return_value.cancel.assert_called_once_with()
        timer.return_value.start.assert_called_once_with()
        self.assertFalse(handler._working)
        self.assertIsNone(handler._no_response_job)

    def test_wrong_acknowledgement_stops_processing(self):
        handler = self.make_handler()
        handler._working = 42
        handler._current_score_run = Mock(return_value=True)
        handler.on_submission_wrong_acknowledge = Mock()
        handler.on_submission_processing = Mock()

        with self.assertLogs('judge.bridge', level='ERROR'):
            handler.on_submission_acknowledged({'submission-id': 99})

        handler.close.assert_called_once_with()
        handler.on_submission_processing.assert_not_called()


class ReceiveExactTestCase(unittest.TestCase):
    def test_recv_exact_joins_partial_reads(self):
        sock = Mock()
        sock.recv.side_effect = [b'ab', b'cd']

        self.assertEqual(_recv_exact(sock, 4), b'abcd')

    def test_recv_exact_rejects_early_eof(self):
        sock = Mock()
        sock.recv.side_effect = [b'ab', b'']

        with self.assertRaises(ValueError):
            _recv_exact(sock, 4)
