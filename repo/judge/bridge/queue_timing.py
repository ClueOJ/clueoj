"""Best-effort timings for initial, committed judge runs. No Django or network I/O."""
import logging
import os
import queue
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

log = logging.getLogger('judge.bridge')
_PATH = os.environ.get('BRIDGE_TIMING_DB')
_events = queue.Queue(maxsize=2048)
_stop = threading.Event()
_thread = None
_dropped = 0
_MAX_MS = 2147483647


def _ms(delta):
    return min(_MAX_MS, max(0, round(delta * 1000)))


class Run:
    def __init__(self, judge, created, received, assigned):
        self.judge = judge
        self.created = created
        self.assigned = assigned
        self.wait = _ms(assigned - received)
        self.begin = None
        self.finished = False

    def started(self, stamp):
        if self.begin is None:
            self.begin = stamp

    def complete(self, end):
        # Called after DB commit, before the handler is released to another job.
        global _dropped
        if self.finished:
            return
        self.finished = True
        try:
            now = time.time()
            elapsed = time.monotonic() - self.assigned
            prepare = grading = to_grade = None
            if self.begin is not None:
                prepare = _ms(self.begin - self.assigned)
                grading = _ms(end - self.begin)
                to_grade = _ms(now - self.created - elapsed + self.begin - self.assigned)
            _events.put_nowait((int(now), self.judge, self.wait, prepare, grading, _ms(now - self.created), to_grade))
        except Exception:
            _dropped += 1


def initial(row, judge, received, assigned):
    if not _thread or received is None:
        return None
    try:
        run = row['batch_scoring'] or {}
        if (row['rejudged_date'] is None and run.get('dispatch_id') and
                (run.get('streak') or {}).get('kind') == 'initial'):
            return Run(judge, row['date'].timestamp(), received, assigned)
    except Exception:
        pass
    return None


def _open(path, started):
    db = sqlite3.connect(path, timeout=0.3)
    try:
        os.chmod(path, 0o640)
        db.executescript("""
            PRAGMA trusted_schema=OFF;
            PRAGMA synchronous=NORMAL;
            PRAGMA max_page_count=16384;
            CREATE TABLE IF NOT EXISTS timing(
              seq INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, judge TEXT NOT NULL,
              wait INTEGER, prepare INTEGER, grading INTEGER, total INTEGER, to_grade INTEGER);
            CREATE INDEX IF NOT EXISTS timing_ts ON timing(ts);
            CREATE TABLE IF NOT EXISTS heartbeat(
              singleton INTEGER PRIMARY KEY CHECK(singleton=1), first_ts INTEGER, covered INTEGER, dropped INTEGER);
        """)
        with db:
            db.execute('INSERT OR IGNORE INTO heartbeat VALUES(1,?,?,0)', (started, started))
        return db
    except Exception:
        db.close()
        raise


def _flush(db, previous):
    # Sequence numbers are local to the spool. No OJ identifiers or verdicts are exported.
    watermark = int(time.time())
    rows = []
    for _ in range(_events.maxsize):
        try:
            rows.append(_events.get_nowait())
        except queue.Empty:
            break
    try:
        with db:
            if rows:
                db.executemany('INSERT INTO timing(ts,judge,wait,prepare,grading,total,to_grade) '
                               'VALUES(?,?,?,?,?,?,?)', rows)
            db.execute('UPDATE heartbeat SET covered=?, dropped=?', (watermark, previous + _dropped))
            db.execute('DELETE FROM timing WHERE seq IN (SELECT seq FROM timing WHERE ts<? LIMIT 4096)',
                       (watermark - 7 * 86400,))
            db.execute('DELETE FROM timing WHERE seq<=(SELECT MAX(seq) FROM timing)-200000')
    except Exception:
        return len(rows)
    return 0


def _write(path):
    global _dropped
    started = int(time.time())
    while True:
        try:
            with closing(_open(path, started)) as db:
                previous = db.execute('SELECT dropped FROM heartbeat').fetchone()[0]
                while True:
                    lost = _flush(db, previous)
                    if lost:
                        _dropped += lost
                    if _stop.is_set():
                        _flush(db, previous)
                        return
                    _stop.wait(5)
        except Exception:
            log.warning('Queue timing spool unavailable, retrying in 60 seconds')
            if _stop.wait(60):
                return


def start():
    global _thread
    if _PATH and _thread is None:
        try:
            worker = threading.Thread(target=_write, args=(Path(_PATH),), name='queue-timing', daemon=True)
            worker.start()
            _thread = worker
        except Exception:
            log.warning('Unable to start queue timing spool')


def stop():
    if _thread:
        _stop.set()
        _thread.join(timeout=1)
