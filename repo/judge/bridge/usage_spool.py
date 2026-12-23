"""Bounded, asynchronous judging usage journal. No Django or remote I/O."""
import logging
import os
import queue
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

logger = logging.getLogger('judge.bridge')
MODE = os.environ.get('BRIDGE_USAGE_MODE', 'off')
if MODE not in ('off', 'events'):
    raise ValueError('BRIDGE_USAGE_MODE must be events or off. Dual writing has been retired.')
ENABLED = MODE == 'events'
if ENABLED and not os.environ.get('BRIDGE_USAGE_GENERATION'):
    raise ValueError('BRIDGE_USAGE_GENERATION must identify the existing usage spool')
PATH = Path(os.environ.get('BRIDGE_USAGE_DB', '/run/clue-queue/usage.sqlite3'))
LIMIT = 500000
TTL = 30 * 86400
BATCH = 512
_events = queue.Queue(maxsize=8192)
_stop = threading.Event()
_thread = None
_dropped = 0
_errors = 0


def seed(path, generation, started):
    """Explicit cutover only. Never recreate a missing spool at startup."""
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o640))
    os.chmod(path, 0o640)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE checkpoint(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                generation TEXT NOT NULL, started INTEGER, covered INTEGER, high INTEGER DEFAULT 0,
                dirty INTEGER DEFAULT 0, unclean INTEGER DEFAULT 0, dropped INTEGER DEFAULT 0,
                errors INTEGER DEFAULT 0, pending INTEGER DEFAULT 0);
            CREATE TABLE attempts(seq INTEGER PRIMARY KEY, uid TEXT UNIQUE NOT NULL, day TEXT NOT NULL,
                owner INTEGER NOT NULL, kind TEXT NOT NULL, micros INTEGER NOT NULL, saved INTEGER NOT NULL);
            CREATE INDEX by_age ON attempts(saved);
        """)
        db.execute('INSERT INTO checkpoint(singleton,generation,started,covered) VALUES(1,?,?,?)',
                   (generation, started, started))


def _open(path, generation):
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True, timeout=0.4)
    try:
        db.executescript('PRAGMA trusted_schema=OFF; PRAGMA synchronous=FULL; PRAGMA max_page_count=40960;')
        with db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT generation,dirty,dropped,errors FROM checkpoint WHERE singleton=1').fetchone()
            if not row or row[0] != generation or not generation:
                raise ValueError('Unrecognized usage spool')
            db.execute('UPDATE checkpoint SET dirty=1,unclean=unclean+dirty')
        return db, row[2:]
    except BaseException:
        db.close()
        raise


def _flush(db, base, rows, now, clean=False):
    # Retry the same batch on failure, including ambiguous commit errors.
    with db:
        db.execute('BEGIN IMMEDIATE')
        high, = db.execute('SELECT high FROM checkpoint').fetchone()
        for row in rows:
            found = db.execute('SELECT uid,day,owner,kind,micros FROM attempts WHERE uid=?', (row[0],)).fetchone()
            if found is not None:
                if found != row:
                    raise ValueError('Conflicting attempt')
                continue
            high += 1
            db.execute('INSERT INTO attempts VALUES(?,?,?,?,?,?,?)', (high, *row, now))
        db.execute('DELETE FROM attempts WHERE seq<=?', (high - LIMIT,))
        db.execute('DELETE FROM attempts WHERE seq IN (SELECT seq FROM attempts WHERE saved<? LIMIT 4096)',
                   (now - TTL,))
        pending = _events.qsize()
        db.execute('UPDATE checkpoint SET high=?, covered=CASE WHEN ? THEN covered ELSE ? END, '
                   'dirty=?, dropped=?, errors=?, pending=?',
                   (high, pending, now, int(not clean), base[0] + _dropped, base[1] + _errors, pending))


def emit(event):
    global _dropped
    try:
        if _stop.is_set():
            raise queue.Full
        _events.put_nowait(event)
    except queue.Full:
        _dropped += 1
        if _dropped == 1:
            logger.error('Judging usage event lost, check spool continuity')


def _write():
    global _errors
    rows = []
    while True:
        try:
            db, base = _open(PATH, os.environ.get('BRIDGE_USAGE_GENERATION'))
            break
        except Exception:
            _errors += 1
            logger.exception('Cannot open usage spool')
            if _stop.wait(5):
                return
    with closing(db):
        while True:
            now = int(time.time())
            while len(rows) < BATCH:
                try:
                    rows.append(_events.get_nowait())
                except queue.Empty:
                    break
            clean = _stop.is_set() and _events.empty()
            try:
                _flush(db, base, rows, now, clean)
            except Exception:
                _errors += 1
                if _errors == 1 or not _errors % 60:
                    logger.exception('Cannot persist judging usage, retaining batch')
                if _stop.wait(2):
                    return  # dirty flag remains set
                continue
            rows.clear()
            if clean:
                return
            if _events.empty():
                _stop.wait(2)


def start():
    global _thread
    if ENABLED and _thread is None:
        _thread = threading.Thread(target=_write, name='judging-usage', daemon=True)
        _thread.start()


def stop():
    if _thread:
        _stop.set()
        _thread.join(timeout=3)
