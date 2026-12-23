import os
import queue
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from judge.bridge import usage_spool as spool


GENERATION = 'a' * 32
NORMAL = ('1' * 32, '2026-12-22', 0, 'normal', 123456)
REJUDGE = ('2' * 32, '2026-12-23', 42, 'rejudge', 0)


class UsageSpoolTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / 'usage.sqlite3'
        self.now = int(time.time())
        spool.seed(self.path, GENERATION, self.now)
        for p in (patch.dict(os.environ, BRIDGE_USAGE_GENERATION=GENERATION),
                  patch.multiple(spool, PATH=self.path, ENABLED=True, _events=queue.Queue(4),
                                 _thread=None, _stop=threading.Event(), _dropped=0, _errors=0)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(spool.stop)

    def test_event_writer_appends_after_last_dual_write_and_drains_before_stop(self):
        db, base = spool._open(self.path, GENERATION)
        with closing(db):
            spool._flush(db, base, [NORMAL], self.now, clean=True)
        spool.start()
        spool.emit(REJUDGE)
        spool.stop()
        self.assertFalse(spool._thread.is_alive())
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT generation,started,high,dirty,unclean,dropped,errors,pending '
                                        'FROM checkpoint').fetchone(), (GENERATION, self.now, 2, 0, 0, 0, 0, 0))
            self.assertEqual(db.execute('SELECT seq,uid,day,owner,kind,micros FROM attempts ORDER BY seq').fetchall(),
                             [(1, *NORMAL), (2, *REJUDGE)])

    def test_refuses_reseed_missing_or_wrong_generation_and_marks_unclean_restart(self):
        with self.assertRaises(FileExistsError):
            spool.seed(self.path, GENERATION, self.now)
        with self.assertRaises(sqlite3.OperationalError):
            spool._open(self.path.with_name('missing'), GENERATION)
        with self.assertRaises(ValueError):
            spool._open(self.path, 'b' * 32)
        db, base = spool._open(self.path, GENERATION)
        with closing(db):
            spool._flush(db, base, [NORMAL], self.now)
        db, base = spool._open(self.path, GENERATION)
        with closing(db):
            self.assertEqual(db.execute('SELECT high,unclean FROM checkpoint').fetchone(), (1, 1))

    def test_replay_and_conflict_leave_checkpoint_and_rows_consistent(self):
        db, base = spool._open(self.path, GENERATION)
        with closing(db):
            spool._flush(db, base, [NORMAL], self.now)
            spool._flush(db, base, [NORMAL], self.now)
            with self.assertRaises(ValueError):
                spool._flush(db, base, [REJUDGE, (*NORMAL[:-1], 7)], self.now)
            self.assertEqual(db.execute('SELECT high FROM checkpoint').fetchone(), (1,))
            self.assertEqual(db.execute('SELECT uid FROM attempts').fetchall(), [(NORMAL[0],)])
            spool._flush(db, base, [REJUDGE], self.now)
            self.assertEqual(db.execute('SELECT high FROM checkpoint').fetchone(), (2,))

    def test_bounded_retention_does_not_reset_sequence(self):
        db, base = spool._open(self.path, GENERATION)
        with closing(db), patch.object(spool, 'LIMIT', 1):
            spool._flush(db, base, [NORMAL, REJUDGE], self.now)
            self.assertEqual(db.execute('SELECT seq FROM attempts').fetchall(), [(2,)])
            spool._flush(db, base, [], self.now + spool.TTL + 1)
            self.assertFalse(db.execute('SELECT 1 FROM attempts').fetchall())
            self.assertEqual(db.execute('SELECT high FROM checkpoint').fetchone(), (2,))

    def test_full_queue_records_loss_without_waiting_for_disk(self):
        with patch.object(spool, '_events', queue.Queue(1)):
            spool.emit(NORMAL)
            with self.assertLogs('judge.bridge', level='ERROR'):
                spool.emit(REJUDGE)
            db, base = spool._open(self.path, GENERATION)
            with closing(db):
                spool._flush(db, base, [spool._events.get_nowait()], self.now)
                self.assertEqual(db.execute('SELECT high,dropped FROM checkpoint').fetchone(), (1, 1))
