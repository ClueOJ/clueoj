"""Read-only inputs shared by judges during one scheduling pass."""
from functools import cached_property

from django.db import connection

from judge.utils.remote_data import remote_manifest_for_problem, storage_ready_for_bootstrap


def ensure_connection():
    # close_if_unusable_or_obsolete treats autocommit=False as obsolete. Our packet
    # and dispatch guards deliberately hold a transaction, so keep its connection.
    if not connection.in_atomic_block:
        connection.close_if_unusable_or_obsolete()


class ProblemAvailability:
    def __init__(self, original):
        self.original = original

    @cached_property
    def remote(self):
        return self.original is not None and remote_manifest_for_problem(self.original) is not None

    @cached_property
    def local(self):
        from judge.models.submission import _problem_data_local_usable

        problem = self.original
        if problem is None or not (self.remote or storage_ready_for_bootstrap(problem)):
            return True
        # A local inventory entry can outlive eviction, including during bootstrap.
        return _problem_data_local_usable(problem.mirror_of if problem.mirror_of_id else problem)


class JudgeSelection:
    """Never retain a selection on a handler or on the queue across retries."""

    def __init__(self, judges):
        self._judges = judges
        self._problems = {}

    @cached_property
    def _remote_by_name(self):
        from judge.models import Judge

        # Registration can schedule a job before the handler has loaded self.judge.
        ensure_connection()
        names = [judge.name for judge in self._judges]
        return dict(Judge.objects.filter(name__in=names).order_by().values_list('name', 'is_remote'))

    def is_remote(self, name):
        flags = self._remote_by_name
        if name not in flags:
            # The database collation may accept a different spelling at handshake.
            from judge.models import Judge
            flags[name] = Judge.objects.filter(name=name, is_remote=True).exists()
        return flags[name]

    def data_for(self, code, submission_id):
        key = submission_id, code
        if key in self._problems:
            return self._problems[key]

        from judge.models import Problem

        # The queue carries the root code. A mirror can have different access
        # rules, so load the submitted problem and its root together.
        problems = Problem.objects.select_related('mirror_of', 'external_problem', 'mirror_of__external_problem').only(
            'code', 'is_locked', 'is_manually_managed', 'external_problem__is_active',
            'mirror_of__code', 'mirror_of__mirror_of', 'mirror_of__is_locked',
            'mirror_of__is_manually_managed', 'mirror_of__external_problem__is_active',
        )
        if submission_id is None:
            original = problems.filter(code=code).first()
        else:
            original = problems.filter(submission__pk=submission_id).first()
        data = ProblemAvailability(original)
        # A single free judge can scan a long queue without revisiting any entry.
        if len(self._judges) > 1:
            self._problems[key] = data
        return data

    def discard(self, code, submission_id):
        self._problems.pop((submission_id, code), None)
