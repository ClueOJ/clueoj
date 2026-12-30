import logging
import time
from collections import namedtuple
from random import random
from threading import RLock

from django.db import connections

from judge.bridge.selection import JudgeSelection
from judge.judge_priority import PRIORITY_COUNT, REJUDGE_PRIORITY, SELECTED_CONTEST_PRIORITY

try:
    from llist import dllist
except ImportError:
    from pyllist import dllist

logger = logging.getLogger('judge.bridge')

PriorityMarker = namedtuple('PriorityMarker', 'priority')


def retry_in_thread(judges):
    # Only the timer owns its thread. Inline callers manage their own transactions.
    try:
        judges.retry_queued()
    finally:
        connections.close_all()


class InvalidSubmission(Exception):
    pass


class DeferredSubmission(Exception):
    """Still valid, but remote readiness changed between selection and dispatch."""


class JudgeList(object):
    priorities = PRIORITY_COUNT

    def __init__(self):
        self.queue = dllist()
        self.priority = [self.queue.append(PriorityMarker(i)) for i in range(self.priorities)]
        self.judges = set()
        self.node_map = {}
        self.submission_map = {}
        self.dispatch_ids = {}
        self.arrivals = {}
        self.lock = RLock()

    def _unassign(self, submission, judge):
        if self.submission_map.get(submission) is judge:
            del self.submission_map[submission]

    def _remove_failed_judge(self, judge, submission):
        self._unassign(submission, judge)
        self.judges.discard(judge)
        judge.disconnect(force=True)

    def _handle_free_judge(self, judge, max_priority=None, selection=None):
        with self.lock:
            selection = selection or JudgeSelection((judge,))
            node = self.queue.first
            priority = 0
            while node:
                if isinstance(node.value, PriorityMarker):
                    if node.value.priority == max_priority:
                        return
                    priority = node.value.priority + 1
                elif priority >= REJUDGE_PRIORITY and self._reserve_last_automatic_judge():
                    return
                else:
                    id, problem, language, source, judge_id, banned_judges = node.value
                    if (judge.name not in banned_judges and
                            judge.can_judge(problem, language, judge_id, submission_id=id, selection=selection)):
                        self.submission_map[id] = judge
                        judge._retry_request = (id, problem, language, source, judge_id, priority, banned_judges)
                        try:
                            judge.submit(id, problem, language, source)
                        except DeferredSubmission:
                            self._unassign(id, judge)
                            selection.discard(problem, id)
                            node = node.next
                            continue
                        except InvalidSubmission:
                            logger.warning('Dropping vanished queued submission %d', id)
                            self._unassign(id, judge)
                            self.dispatch_ids.pop(id, None)
                            self.arrivals.pop(id, None)
                            self.queue.remove(node)
                            del self.node_map[id]
                            return self._handle_free_judge(judge, max_priority)
                        except Exception:
                            logger.exception('Failed to dispatch %d (%s, %s) to %s', id, problem, language, judge.name)
                            self._remove_failed_judge(judge, id)
                            self._retry_free_judges(max_priority=max_priority)
                            return
                        logger.info('Dispatched queued submission %d: %s', id, judge.name)
                        self.queue.remove(node)
                        del self.node_map[id]
                        break
                node = node.next

    def _automatic_judges(self):
        return [judge for judge in self.judges if not judge.is_disabled and not judge.manual_only]

    def _reserve_last_automatic_judge(self):
        automatic = self._automatic_judges()
        return len(automatic) > 1 and sum(not judge.working for judge in automatic) <= 1

    def register(self, judge):
        with self.lock:
            # Disconnect all judges with the same name, see <https://github.com/DMOJ/online-judge/issues/828>
            self.disconnect(judge.name, force=True)
            self.judges.add(judge)
            self._handle_free_judge(judge)

    def disconnect(self, judge_id, force=False):
        with self.lock:
            for judge in self.judges:
                if judge.name == judge_id:
                    judge.disconnect(force=force)

    def update_problems(self, judge):
        with self.lock:
            self._handle_free_judge(judge)

    def retry_queued(self):
        with self.lock:
            self._retry_free_judges()

    def _retry_free_judges(self, max_priority=None, skip=None):
        judges = [judge for judge in self.judges if judge is not skip and not judge.working]
        selection = JudgeSelection(judges)
        for judge in judges:
            if judge in self.judges and not judge.working:
                self._handle_free_judge(judge, max_priority, selection)

    def defer(self, judge, submission, dispatch_id):
        with self.lock:
            if self.submission_map.get(submission) is not judge or judge.get_current_submission() != submission:
                return
            request = judge._retry_request
            self._unassign(submission, judge)
            judge._working = False
            judge._remote_preparing = False
            judge._remote_run = None
            self.dispatch_ids.pop(submission, None)
            # A separately requested rejudge may already be queued. Do not replace its token.
            if submission not in self.node_map:
                self.judge(*request, dispatch_id=dispatch_id, received=self.arrivals.get(submission))

    def update_disable_judge(self, judge_id, is_disabled):
        with self.lock:
            for judge in self.judges:
                if judge.name == judge_id:
                    judge.is_disabled = is_disabled
                    if not is_disabled and not judge.working:
                        self._handle_free_judge(judge)

    def remove(self, judge):
        with self.lock:
            sub = judge.get_current_submission()
            if sub is not None:
                self._unassign(sub, judge)
                if sub not in self.node_map and sub not in self.submission_map:
                    self.arrivals.pop(sub, None)
            self.judges.discard(judge)

            # Release the rejudge reservation when only one automatic judge remains.
            automatic = self._automatic_judges()
            if len(automatic) == 1 and not automatic[0].working:
                self._handle_free_judge(automatic[0])

    def __iter__(self):
        return iter(self.judges)

    def on_judge_free(self, judge, submission):
        logger.info('Judge available after grading %d: %s', submission, judge.name)
        with self.lock:
            if self.submission_map.get(submission) is not judge or judge.get_current_submission() != submission:
                logger.error('Judge %s tried to release unassigned submission %d (working on %s)',
                             judge.name, submission, judge.get_current_submission())
                return False
            del self.submission_map[submission]
            if submission not in self.node_map:
                self.dispatch_ids.pop(submission, None)
                self.arrivals.pop(submission, None)
            judge._working = False
            self._handle_free_judge(judge)
            return True

    def abort(self, submission):
        logger.info('Abort request: %d', submission)
        with self.lock:
            try:
                self.submission_map[submission].abort()
                return True
            except KeyError:
                try:
                    node = self.node_map[submission]
                except KeyError:
                    pass
                else:
                    self.queue.remove(node)
                    del self.node_map[submission]
                    self.dispatch_ids.pop(submission, None)
                    self.arrivals.pop(submission, None)
                return False

    def abort_problem(self, problem_id):
        from judge.utils.problem_mirror import mirror_problem_ids
        from judge.models import Submission
        with self.lock:
            ids = list(Submission.objects.filter(
                problem_id__in=mirror_problem_ids(problem_id), status='AB',
                pk__in=set(self.submission_map) | set(self.node_map),
            ).values_list('pk', flat=True))
            for submission_id in ids:
                self.abort(submission_id)

    def check_priority(self, priority):
        return type(priority) is int and 0 <= priority < self.priorities

    def judge(self, id, problem, language, source, judge_id, priority, banned_judges=[], dispatch_id=None,
              received=None):
        received = time.monotonic() if received is None else received
        with self.lock:
            if id in self.node_map:
                if not dispatch_id or self.dispatch_ids.get(id) == dispatch_id:
                    return
                self.queue.remove(self.node_map.pop(id))
            if id in self.submission_map:
                if not dispatch_id or getattr(self.submission_map[id], '_dispatch_id', None) == dispatch_id:
                    return
                # A manually requested new run waits for the cancelled worker to release its slot.
                self.dispatch_ids[id] = dispatch_id
                self.arrivals[id] = received
                self.node_map[id] = self.queue.insert(
                    (id, problem, language, source, judge_id, banned_judges), self.priority[priority])
                return

            if dispatch_id:
                self.dispatch_ids[id] = dispatch_id
            self.arrivals[id] = received

            selection = JudgeSelection(self.judges)
            candidates = []
            # With no free slot we can enqueue without touching the DB. Otherwise
            # count busy compatible judges too, to reserve the last slot on rejudge.
            if any(not judge.working and not judge.is_disabled and (judge_id or not judge.manual_only)
                   for judge in self.judges):
                candidates = [
                    judge for judge in self.judges
                    if judge.name not in banned_judges and
                    judge.can_judge(problem, language, judge_id, submission_id=id, selection=selection)
                ]
            available = [judge for judge in candidates if not judge.working and not judge.is_disabled]
            if judge_id:
                logger.info('Specified judge %s is%savailable', judge_id, ' ' if available else ' not ')
            else:
                logger.info('Free judges: %d', len(available))

            while available:
                # Schedule the submission on the judge reporting least load.
                judge = min(available, key=lambda judge: (judge.load, random()))
                if not isinstance(self.queue.first.value, PriorityMarker):
                    # Give queued priority contests first use of this judge if their tests are ready.
                    self._handle_free_judge(judge, max_priority=SELECTED_CONTEST_PRIORITY, selection=selection)
                    available = [candidate for candidate in available
                                 if candidate in self.judges and not candidate.working]
                    if judge not in available:
                        continue
                if len(candidates) > 1 and len(available) == 1 and priority >= REJUDGE_PRIORITY:
                    break
                logger.info('Dispatched submission %d to: %s', id, judge.name)
                self.submission_map[id] = judge
                judge._retry_request = (id, problem, language, source, judge_id, priority, banned_judges)
                try:
                    judge.submit(id, problem, language, source)
                except DeferredSubmission:
                    self._unassign(id, judge)
                    self.node_map[id] = self.queue.insert(
                        (id, problem, language, source, judge_id, banned_judges), self.priority[priority])
                    self._retry_free_judges(skip=judge)
                except InvalidSubmission:
                    logger.warning('Dropping vanished submission %d', id)
                    self._unassign(id, judge)
                    self.dispatch_ids.pop(id, None)
                    self.arrivals.pop(id, None)
                    return
                except Exception:
                    logger.exception('Failed to dispatch %d (%s, %s) to %s', id, problem, language, judge.name)
                    self._remove_failed_judge(judge, id)
                    return self.judge(id, problem, language, source, judge_id, priority, banned_judges,
                                      dispatch_id, received)
                return

            self.node_map[id] = self.queue.insert(
                (id, problem, language, source, judge_id, banned_judges),
                self.priority[priority],
            )
            logger.info('Queued submission: %d', id)
