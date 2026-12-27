"""One collector, independent stop-and-wait delivery per configured destination."""
import json
import logging
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import requests
from django.db import DatabaseError, close_old_connections, connections

from judge.contest_export import changes
from judge.contest_export.source import Source, record, utc
from judge.utils.contest_export import ExportConfigError, load_catalog, selection, token_for

logger = logging.getLogger(__name__)
SCHEMA = 'clueoj.contest.v1'
BATCH = 200
HEARTBEAT = 10
RECONCILE = 120


def serialize(packet):
    return json.dumps(packet, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()


def authorized_post(link, body):
    """Re-read the control plane before each attempt, including retries queued in the executor."""
    close_old_connections()
    try:
        current = selection()
        route = load_catalog().get(link.route.destination)
        if (not current or current[:2] != link.contest or current[2].get(link.route.destination) != link.activation
                or route != link.route or token_for(route) != link.token):
            return None
        with requests.Session() as session:
            session.trust_env = False  # do not send through implicit proxies or .netrc
            with session.post(route.url, data=body, headers={'Authorization': 'Bearer ' + link.token,
                              'Content-Type': 'application/json'}, allow_redirects=False, timeout=(2, 4),
                              stream=True) as response:
                if response.status_code == 409:
                    return {'resync': True}
                if response.status_code != 200:
                    raise ValueError('Receiver did not accept packet')
                payload = response.raw.read(4097, decode_content=True)
                if len(payload) > 4096:
                    raise ValueError('Oversized ACK')
                return json.loads(payload)
    finally:
        connections.close_all()


class Link:
    def __init__(self, contest, route, activation, token):
        self.contest, self.route, self.activation, self.token = contest, route, activation, token
        self.future = None
        self.reset()

    def reset(self):
        self.stream = None
        self.seq = 0
        self.retry_at = self.heartbeat_at = 0
        self.failures = 0
        self.body = None
        self.queue = deque()
        self.pending = {}
        self.initializing = True

    def stage(self, updates):
        if self.stream:
            for row in updates:
                self.pending[row['entity'], row['id']] = row

    def snapshot(self, rows):
        counts = Counter(kind for kind, pk in rows)
        self.queue.append(('snapshot.begin', {}))
        values = [record(key, value) for key, value in rows.items()]
        for i in range(0, len(values), BATCH):
            self.queue.append(('snapshot.chunk', {'records': values[i:i+BATCH]}))
        self.queue.append(('snapshot.end', {'counts': dict(counts)}))

    def prepare(self, now):
        if self.body is not None:
            return self.body
        if not self.stream:
            kind, fields = 'hello', {}
        else:
            if not self.queue and self.initializing:
                # Fold in everything that changed during snapshot transfer before publishing.
                self.initializing = False
                if self.pending:
                    self.queue.append(('delta', {'records': list(self.pending.values())}))
                    self.pending.clear()
                self.queue.append(('ready', {}))
            if self.queue:
                kind, fields = self.queue.popleft()
            elif self.pending:
                kind, fields = 'delta', {'records': list(self.pending.values())}
                self.pending.clear()
            elif now >= self.heartbeat_at:
                kind, fields = 'heartbeat', {}
            else:
                return None
        packet = dict(schema=SCHEMA, contest_key=self.contest[1], stream_id=self.stream,
                      seq=self.seq, type=kind, sent_at=utc(datetime.now(timezone.utc)), **fields)
        # Large rejudges must not create a single unbounded HTTP request.
        records = fields.get('records', [])
        while len(records) > 1 and (len(records) > BATCH or len(serialize(packet)) > 2_000_000):
            mid = len(records) // 2
            self.queue.appendleft((kind, {'records': records[mid:]}))
            records = packet['records'] = records[:mid]
        self.body = serialize(packet)
        return self.body

    def acknowledge(self, ack, rows, now):
        if ack is None or ack.get('resync') is True:
            self.reset()
            self.retry_at = now + 1
            return
        if (ack.get('seq') != self.seq or not isinstance(ack.get('stream_id'), str)
                or not ack['stream_id'] or (self.stream and ack['stream_id'] != self.stream)):
            raise ValueError('Invalid ACK')
        if not self.stream:
            self.stream = ack['stream_id']
            self.snapshot(rows)
        self.seq += 1
        self.body = None
        self.failures = 0
        self.heartbeat_at = now + HEARTBEAT

    def pump(self, now, rows, pool):
        if self.future is not None:
            if not self.future.done():
                return
            try:
                self.acknowledge(self.future.result(), rows, now)
            except Exception as exc:
                self.failures += 1
                self.retry_at = now + min(15, 2 ** min(self.failures-1, 4))
                logger.warning('Contest export %s retry %d (%s)', self.route.destination, self.failures,
                               type(exc).__name__)
            finally:
                self.future = None
        if now >= self.retry_at:
            body = self.prepare(now)
            if body:
                self.future = pool.submit(authorized_post, self, body)


class Sender:
    def __init__(self):
        self.links = {}
        self.contest = None
        self.next_refresh = 0
        self.source = None

    def configure(self, selected, catalog):
        if not selected:
            self.links.clear()
            self.source = self.contest = None
            return
        contest = selected[:2]
        if self.contest != contest:
            self.links.clear()
            self.contest = contest
            self.source = Source(contest[0])
            self.next_refresh = 0
        live = {}
        for name, generation in selected[2].items():
            try:
                route = catalog[name]
                token = token_for(route)
            except (KeyError, ExportConfigError):
                continue
            old = self.links.get(name)
            if old and (old.activation, old.route, old.token) == (generation, route, token):
                live[name] = old
            else:
                live[name] = Link(contest, route, generation, token)
        self.links = live

    def tick(self, pool):
        now = time.monotonic()
        selected = selection()
        if not selected:
            if self.contest:
                changes.deactivate()
            self.configure(None, {})
            return
        self.configure(selected, load_catalog())
        if not self.links:
            self.next_refresh = 0
            return
        dirty = changes.claim(self.contest[0])
        if now >= self.next_refresh:
            dirty = ['refresh']
        if dirty:
            delta = self.source.refresh(dirty)
            for link in self.links.values():
                link.stage(delta)
            changes.finish()
            if 'refresh' in dirty:
                self.next_refresh = now + RECONCILE
        for link in self.links.values():
            link.pump(now, self.source.rows, pool)

    def run(self):
        with ThreadPoolExecutor(max_workers=16, thread_name_prefix='export') as pool:
            while True:
                started = time.monotonic()
                try:
                    self.tick(pool)
                except DatabaseError:
                    # Losing this connection also loses the singleton lock. Restart with a full snapshot.
                    raise
                except Exception as exc:
                    logger.error('Contest export paused (%s)', type(exc).__name__)
                    self.configure(None, {})
                    time.sleep(2)
                delay = .25 if self.links else 1
                time.sleep(max(0, delay - (time.monotonic()-started)))
