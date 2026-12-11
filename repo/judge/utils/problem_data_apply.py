from contextlib import ExitStack, contextmanager

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.translation import gettext as _

from judge.models import Problem, ProblemData, ProblemTestDataUsage, StorageProblemUsage
from judge.utils import test_data_lock
from judge.utils.problem_data import has_applied_empty_tests, problem_data_lock, rollback_problem_data_files
from judge.utils.problem_test_data_usage import save_test_data_usage
from judge.utils.remote_data import publish_manifest
from judge.utils.subtask_scoring import test_data_edit


def archived_test_data_usage(problem):
    if not getattr(settings, 'STORAGE_PLATFORM_ENABLED', False) or has_applied_empty_tests(problem):
        return None
    usage = StorageProblemUsage.objects.filter(
        problem_id=problem.pk, catalog_state='present', local_status='missing',
    ).first()
    if usage is not None and (usage.r2_status or '').upper() == 'READY':
        return usage
    return None


@contextmanager
def edit_problem_data(problem, *, writes_files, check_problem=None):
    # Retry abort delivery before taking the DB and file locks.
    if not problem.is_locked:
        test_data_lock.abort_test_submissions(problem.pk)
    with ExitStack() as files, test_data_lock.locked_problem(problem.pk) as current:
        if check_problem is not None:
            check_problem(current)
        test_data_lock.require_editing(current)
        if writes_files:
            files.enter_context(problem_data_lock('problem:%s' % current.pk, timeout=0))
            files.enter_context(rollback_problem_data_files(current))
            # Release the file lock after DB commit and before notifying storage.
            transaction.on_commit(files.close)
        with test_data_edit([current.pk]):
            yield current


def finish_problem_data_apply(problem, *, scoring_only=False, data_source_only=False):
    data = ProblemData.objects.filter(problem=problem).first()
    if not scoring_only and not data_source_only and data and data.feedback:
        raise ValidationError(data.feedback)
    if not (problem.is_manually_managed or problem.is_mirror or problem.has_external_problem):
        if data and data.tests_applied_empty:
            # Empty Apply deliberately keeps the admission gate closed.
            save_test_data_usage(problem, data)
            return
        if not scoring_only and not (data and data.has_yml()):
            raise ValidationError(_('Define valid test cases before applying the test data.'))
    manifest = publish_manifest(problem)
    if data_source_only or (not scoring_only and not save_test_data_usage(problem, data, manifest)):
        ProblemTestDataUsage.objects.filter(problem=problem).delete()
    Problem.objects.filter(pk=problem.pk).update(is_locked=True)
