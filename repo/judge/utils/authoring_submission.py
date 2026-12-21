"""Practice submissions admitted through MCP and graded by ClueOJ."""

import logging
from collections import defaultdict
from pathlib import PurePath

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q, Value
from django.db.models.functions import Coalesce
from django.http import Http404
from django.utils import timezone

from judge.judgeapi import record_terminal_update
from judge.models import ContestProblem, Language, MCPSubmission, Problem, Profile, Submission, SubmissionSource
from judge.utils.authoring import AuthoringConflict, text_field
from judge.utils.exam_offline import active_attempt
from judge.utils.invocation_report import classify
from judge.utils.submission_limits import submission_queue_full
from judge.utils.test_data_lock import locked_problem

logger = logging.getLogger(__name__)
SUBMISSION_LANGUAGES = {'.cpp': 'CPP20', '.py': 'PYPY3'}
SUBMISSION_MAX_BYTES = 65536


class SubmissionQueueFull(Exception):
    pass


class SubmissionJudgeUnavailable(Exception):
    pass


def read_solution_file(upload):
    key = SUBMISSION_LANGUAGES.get(PurePath(upload.name).suffix.lower())
    if key is None:
        raise ValidationError('Upload a .cpp or .py source file.')
    try:
        source = upload.read().decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        raise ValidationError('The source file must use UTF-8.') from exc
    return key, text_field(source, 'Source code', SUBMISSION_MAX_BYTES)


def dispatch_submission(submission):
    try:
        submission.judge(force_judge=True)
    except Exception:
        logger.exception('MCP submission %s could not be dispatched', submission.pk)
        # A failure after handoff must not replace a result from the judge.
        pending = Submission.objects.filter(status='QU', batch_scoring__isnull=True)
        record_terminal_update(submission.pk, queryset=pending, status='IE', result='IE',
                               error='The submission could not be queued for judging.', judged_date=timezone.now())


def create_practice_submission(token, code, key, source, request_key):
    try:
        problem_id = Problem.objects.values_list('pk', flat=True).get(code=code, is_organization_private=False)
    except Problem.DoesNotExist as exc:
        raise Http404() from exc

    with transaction.atomic():
        profile = Profile.objects.select_for_update().get(user=token.owner)
        with locked_problem(problem_id) as problem:
            if problem.is_organization_private or problem.code != code:
                raise Http404()
            if request_key is not None:
                previous = MCPSubmission.objects.filter(token=token, request_key=request_key).select_related(
                    'submission__language', 'submission__source',
                ).first()
                if previous is not None:
                    submission = previous.submission
                    if (submission.problem_id, submission.language.key, submission.source.source) != (
                            problem.id, key, source):
                        raise AuthoringConflict('This request_key has already been used for a different submission.')
                    return submission

            if active_attempt(profile.pk):
                raise AuthoringConflict('Finish the offline exam before submitting a practice solution.')
            participation = profile.current_contest
            if (participation and not participation.ended and
                    ContestProblem.objects.filter(contest_id=participation.contest_id, problem=problem).exists()):
                raise AuthoringConflict('This problem belongs to your active contest. Submit through the contest.')
            if submission_queue_full(profile):
                raise SubmissionQueueFull()

            language = Language.objects.filter(key=key, file_only=False).first()
            if language is None:
                raise SubmissionJudgeUnavailable(f'The {key} runtime is unavailable.')
            if problem.has_external_problem:
                if not problem.is_external:
                    raise SubmissionJudgeUnavailable('The external judge is unavailable for this problem.')
                allowed = problem.external_problem.get_vjudge_language(language)
            else:
                allowed = problem.allowed_languages.filter(pk=language.pk).exists()
            if not allowed:
                raise ValidationError(f'This problem does not support {key}.')

            try:
                submission = Submission.objects.create(user=profile, problem=problem, language=language)
            except ValidationError as exc:
                raise AuthoringConflict(exc.messages) from exc
            submission.source = SubmissionSource.objects.create(submission=submission, source=source)
            MCPSubmission.objects.create(submission=submission, token=token, request_key=request_key)
            transaction.on_commit(lambda: dispatch_submission(submission))
    return submission


def read_subtask_page(submission, offset, limit):
    results = submission.batch_results.filter(batch__gt=0)
    count = results.count()
    batches = list(results[offset:offset + limit])
    cases_by_batch = defaultdict(list)
    for case in submission.test_cases.filter(batch__in=[batch.batch for batch in batches]).only('batch', 'status'):
        cases_by_batch[case.batch].append(case)
    rows = []
    for batch in batches:
        cases = cases_by_batch[batch.batch]
        rows.append({'batch_id': batch.batch, 'scoring_type': batch.scoring_type, 'points': batch.points,
                     'total': batch.total, 'case_count': len(cases),
                     'result': classify(cases, batch.points, batch.total, mode=batch.scoring_type)})
    return rows, count


def read_case_page(submission, offset, limit, batch_id):
    cases = submission.test_cases.order_by('case')
    if batch_id == 0:
        cases = cases.filter(Q(batch__isnull=True) | Q(batch=0))
    elif batch_id is not None:
        cases = cases.filter(batch=batch_id)
    count = cases.count()
    rows = cases.values('status', 'time', 'memory', 'points', 'total', case_id=F('case'),
                        batch_id=Coalesce('batch', Value(0)))[offset:offset + limit]
    return list(rows), count
