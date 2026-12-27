"""Non-critical Redis hints. The sender refreshes from SQL on startup, gaps and reconciliation."""
import logging
import os
from functools import lru_cache

from django.conf import settings
from django.db import transaction
from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry

logger = logging.getLogger(__name__)
ACTIVE = 'clueoj:export:v1:active'
PENDING = 'clueoj:export:v1:pending'
CLAIMED = 'clueoj:export:v1:claimed'

# One round trip and no writes for unrelated contests. A stopped exporter expires.
MARK = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    redis.call('SADD', KEYS[2], ARGV[2])
    redis.call('EXPIRE', KEYS[2], 300)
end
"""
CLAIM = """
local old = redis.call('GET', KEYS[1])
redis.call('SET', KEYS[1], ARGV[1], 'EX', 30)
if old ~= ARGV[1] or redis.call('EXISTS', KEYS[3]) == 1 then
    redis.call('DEL', KEYS[2], KEYS[3])
    return {'refresh'}
end
if redis.call('EXISTS', KEYS[2]) == 0 then return {} end
redis.call('RENAME', KEYS[2], KEYS[3])
return redis.call('SMEMBERS', KEYS[3])
"""


@lru_cache(maxsize=2)
def client(worker=False):
    timeout = 2 if worker else 0.05
    return Redis.from_url(settings.CACHES['default']['LOCATION'], socket_timeout=timeout,
                          socket_connect_timeout=timeout, decode_responses=True, retry=Retry(NoBackoff(), 0))


def mark(contest_id, change='refresh'):
    if not contest_id or not os.environ.get('CONTEST_EXPORT_CONFIG'):
        return

    def enqueue():
        try:
            client().eval(MARK, 2, ACTIVE, PENDING, contest_id, change)
        except Exception:
            # The OJ has committed. Never break judging or later on_commit callbacks.
            logger.warning('Contest export notification unavailable', exc_info=False)

    transaction.on_commit(enqueue)


def mark_submission(submission):
    # Some terminal error paths update the Submission directly without saving ContestSubmission.
    if os.environ.get('CONTEST_EXPORT_CONFIG'):
        mark(submission.contest_object_id, f's:{submission.pk}')


def claim(contest_id):
    return client(True).eval(CLAIM, 3, ACTIVE, PENDING, CLAIMED, contest_id)


def finish():
    client(True).delete(CLAIMED)


def deactivate():
    client(True).delete(ACTIVE, PENDING, CLAIMED)
