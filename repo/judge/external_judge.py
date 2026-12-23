import logging
import re
import uuid

from django.utils import timezone
from django.utils.translation import gettext as _

from judge import event_poster as event
from judge.models import ExternalSubmission, Submission, SubmissionTestCase
from judge.utils.external_judge_client import ExternalJudgeClient, ExternalJudgeError, user_safe_message


logger = logging.getLogger('judge.external_judge')


SELECTED_LANGUAGE_RESPONSE_KEY = '_clueoj_selected_external_language'

STATUS_MAP = {
    'AC': ('D', 'AC'),
    'WA': ('D', 'WA'),
    'TLE': ('D', 'TLE'),
    'TIMEOUT': ('D', 'TLE'),
    'MLE': ('D', 'MLE'),
    'RE': ('D', 'RTE'),
    'RTE': ('D', 'RTE'),
    'IR': ('D', 'IR'),
    'CE': ('CE', 'CE'),
    'IE': ('IE', 'IE'),
    'OLE': ('D', 'OLE'),
    'PE': ('D', 'WA'),
}

PROCESSING_STATUS_CANONICALS = {
    'PENDING',
    'QUEUED',
    'POLLING',
    'PROCESSING',
    'RUNNING',
    'SUBMITTING',
}

PROCESSING_SYSTEM_STATUSES = {
    'pending',
    'queued',
    'polling',
    'processing',
    'running',
    'submitting',
}


def get_language_mapping(external_problem, language):
    return external_problem.get_language_mapping(language)


def mapping_vjudge_id(mapping):
    if not isinstance(mapping, dict):
        return None
    return mapping.get('vjudge_id')


def selected_external_language_mapping(submission, external_problem, ext_sub=None):
    mapping = getattr(submission, '_external_language_mapping', None)
    if mapping_vjudge_id(mapping):
        return mapping

    raw_response = getattr(ext_sub, 'raw_response', None) if ext_sub is not None else None
    if isinstance(raw_response, dict):
        mapping = raw_response.get(SELECTED_LANGUAGE_RESPONSE_KEY)
        if mapping_vjudge_id(mapping):
            return mapping

    return get_language_mapping(external_problem, submission.language)


def raw_response_with_selected_language(raw_response, mapping):
    data = raw_response.copy() if isinstance(raw_response, dict) else {}
    if mapping_vjudge_id(mapping):
        data[SELECTED_LANGUAGE_RESPONSE_KEY] = {
            'clueoj_key': mapping.get('clueoj_key') or '',
            'vjudge_id': mapping_vjudge_id(mapping),
            'vjudge_name': mapping.get('vjudge_name') or '',
        }
    return data


def _status_token(value, *, upper=True):
    token = re.sub(r'[\s-]+', '_', str(value or '').strip())
    return token.upper() if upper else token.lower()


def _external_system_status(data):
    if not isinstance(data, dict):
        return ''
    return _status_token(data.get('systemStatus') or data.get('status'), upper=False)


def get_external_status_canonical(data):
    if not isinstance(data, dict):
        return ''
    raw_status = data.get('rawVjudgeStatus') or {}
    if not isinstance(raw_status, dict):
        raw_status = {}
    status = (
        data.get('statusCanonical') or
        data.get('vjudgeStatusCanonical') or
        raw_status.get('statusCanonical') or
        raw_status.get('vjudgeStatusCanonical')
    )
    return _status_token(status)


def external_result_is_processing(data):
    status_canonical = get_external_status_canonical(data)
    system_status = _external_system_status(data)
    processing = data.get('processing') if isinstance(data, dict) else None
    return (
        processing is True or
        status_canonical in PROCESSING_STATUS_CANONICALS or
        system_status in PROCESSING_SYSTEM_STATUSES
    )


def external_result_is_submit_failed(data):
    status_canonical = get_external_status_canonical(data)
    system_status = _external_system_status(data)
    return (
        status_canonical.startswith('SUBMIT_FAILED') or
        system_status.startswith('submit_failed')
    )


def external_error_message(data, default=None):
    if not isinstance(data, dict):
        return default
    message = data.get('errorMessage')
    if message is None:
        return default
    message = str(message).strip()
    return message or default


def get_external_score_text(data):
    if not isinstance(data, dict):
        return None
    raw_status = data.get('rawVjudgeStatus') or {}
    if not isinstance(raw_status, dict):
        raw_status = {}
    return (
        data.get('scoreText') or
        data.get('vjudgeScoreText') or
        raw_status.get('scoreText') or
        raw_status.get('vjudgeScoreText')
    )


def set_external_submission_error(submission, message, *, result='IE'):
    status = 'CE' if result == 'CE' else 'IE'
    updated = Submission.objects.filter(pk=submission.id, status__in=Submission.IN_PROGRESS_GRADING_STATUS).update(
        status=status,
        result=result,
        points=0,
        case_points=0,
        case_total=submission.problem.points,
        error=message,
        judged_date=timezone.now(),
    )
    if not updated:
        return
    submission.refresh_from_db()
    _finish_submission_updates(submission)


def _start_external_submission(submission):
    Submission.objects.filter(id=submission.id).update(status='P', judged_date=timezone.now())
    submission.refresh_from_db()
    event.post('sub_%s' % submission.id_secret, {'type': 'grading-begin'})
    from judge.judgeapi import _post_update_submission
    _post_update_submission(submission)


def schedule_external_submission(submission, rejudge=False, batch_rejudge=False):
    submission.refresh_from_db()

    try:
        external_problem = submission.problem.external_problem
    except Exception:
        set_external_submission_error(submission, _('This problem is not configured for external judge.'))
        return False

    if not external_problem.is_active:
        set_external_submission_error(submission, _('This problem is temporarily not accepting submissions.'))
        return False
    if not external_problem.config_id or not external_problem.config or not external_problem.config.is_active:
        set_external_submission_error(submission, _('This problem is temporarily not accepting submissions.'))
        return False

    try:
        existing_ext_sub = submission.external_submission
    except ExternalSubmission.DoesNotExist:
        existing_ext_sub = None
    mapping = selected_external_language_mapping(submission, external_problem, existing_ext_sub)
    vjudge_language_id = mapping_vjudge_id(mapping or {})
    if not vjudge_language_id:
        set_external_submission_error(
            submission,
            _('Language %(language)s is not supported for this problem.') % {
                'language': submission.language.name,
            },
            result='CE',
        )
        return False

    _start_external_submission(submission)

    if rejudge or batch_rejudge:
        ExternalSubmission.objects.filter(submission=submission).delete()

    expected_submission_id = uuid.uuid4()
    ExternalSubmission.objects.update_or_create(
        submission=submission,
        defaults={
            'config': external_problem.config,
            'pcd_submission_id': expected_submission_id,
            'pcd_system_status': 'queued',
            'pcd_status_canonical': None,
            'pcd_vjudge_run_id': None,
            'pcd_remote_url': None,
            'pcd_runtime_ms': None,
            'pcd_memory_kb': None,
            'pcd_score_text': None,
            'last_polled_at': None,
            'poll_attempts': 0,
            'raw_response': raw_response_with_selected_language({}, mapping),
        },
    )

    from judge.tasks.external_judge import submit_external_submission
    try:
        submit_external_submission.apply_async(
            args=[submission.id, rejudge, batch_rejudge, str(expected_submission_id)],
        )
    except Exception:
        logger.exception(
            'Failed to enqueue external submission task: submission_id=%s rejudge=%s batch_rejudge=%s',
            submission.id,
            rejudge,
            batch_rejudge,
        )
        set_external_submission_error(
            submission,
            _('Could not enqueue the external judge submission. Please try again later.'),
        )
        return False

    return True


def perform_external_submission(submission, rejudge=False, batch_rejudge=False, expected_submission_id=None):
    submission.refresh_from_db()

    try:
        external_problem = submission.problem.external_problem
    except Exception:
        set_external_submission_error(submission, _('This problem is not configured for external judge.'))
        return False

    if not external_problem.is_active:
        set_external_submission_error(submission, _('This problem is temporarily not accepting submissions.'))
        return False
    if not external_problem.config_id or not external_problem.config or not external_problem.config.is_active:
        set_external_submission_error(submission, _('This problem is temporarily not accepting submissions.'))
        return False

    ext_sub_filter = {'submission': submission}
    if expected_submission_id is not None:
        ext_sub_filter['pcd_submission_id'] = expected_submission_id

    if not ExternalSubmission.objects.filter(**ext_sub_filter).exists():
        logger.info(
            'Ignoring stale external submit task: submission_id=%s expected_submission_id=%s',
            submission.id,
            expected_submission_id,
        )
        return False

    ext_sub = ExternalSubmission.objects.filter(**ext_sub_filter).first()
    if ext_sub is None:
        return False

    mapping = selected_external_language_mapping(submission, external_problem, ext_sub)
    vjudge_language_id = mapping_vjudge_id(mapping or {})
    if not vjudge_language_id:
        set_external_submission_error(
            submission,
            _('Language %(language)s is not supported for this problem.') % {
                'language': submission.language.name,
            },
            result='CE',
        )
        return False

    if submission.status != 'P':
        _start_external_submission(submission)

    try:
        client = ExternalJudgeClient(external_problem.config)
        response = client.submit(
            oj=external_problem.oj,
            problem_id=external_problem.external_problem_id,
            language=vjudge_language_id,
            source=submission.source.source,
            open=True,
        )
    except ExternalJudgeError as exc:
        logger.warning(
            'External submit failed: config=%s submission_id=%s status=%s error=%s',
            getattr(external_problem.config, 'name', '<unknown>'),
            submission.id,
            getattr(exc, 'status_code', None),
            exc,
        )
        set_external_submission_error(submission, user_safe_message(exc))
        return False

    external_submission_id = response.get('submissionId')
    system_status = response.get('systemStatus') or response.get('status') or 'pending'
    if external_result_is_submit_failed(response) or not external_submission_id:
        ext_sub.pcd_system_status = system_status
        ext_sub.pcd_status_canonical = get_external_status_canonical(response) or None
        ext_sub.raw_response = raw_response_with_selected_language(response, mapping)
        ext_sub.save(update_fields=['pcd_system_status', 'pcd_status_canonical', 'raw_response', 'updated_at'])
        error_msg = external_error_message(response, _('External judge rejected this submission.'))
        set_external_submission_error(submission, error_msg)
        return False

    try:
        external_submission_id = uuid.UUID(str(external_submission_id))
    except (TypeError, ValueError):
        set_external_submission_error(submission, _('External judge returned an invalid submissionId.'))
        return False

    update_filter = {'id': ext_sub.id}
    if expected_submission_id is not None:
        update_filter['pcd_submission_id'] = expected_submission_id

    updated = ExternalSubmission.objects.filter(**update_filter).update(
        config=external_problem.config,
        pcd_submission_id=external_submission_id,
        pcd_system_status=system_status,
        pcd_status_canonical=get_external_status_canonical(response) or None,
        pcd_vjudge_run_id=response.get('vjudgeRunId'),
        pcd_remote_url=response.get('remoteUrl') or None,
        pcd_runtime_ms=response.get('runtimeMs'),
        pcd_memory_kb=response.get('memoryKb'),
        pcd_score_text=get_external_score_text(response),
        last_polled_at=None,
        poll_attempts=0,
        raw_response=raw_response_with_selected_language(response, mapping),
        updated_at=timezone.now(),
    )

    if not updated:
        logger.info(
            'Ignoring stale external submit result: submission_id=%s expected_submission_id=%s actual=%s',
            submission.id,
            expected_submission_id,
            external_submission_id,
        )
        return False

    from judge.tasks.external_judge import poll_external_submission
    poll_external_submission.apply_async(
        args=[submission.id, str(external_submission_id)],
        countdown=external_problem.config.poll_interval_seconds,
    )

    if submission.status == 'P':
        from judge.judgeapi import _post_update_submission
        _post_update_submission(submission)
    return True


def handle_external_submission(submission, rejudge=False, batch_rejudge=False):
    return schedule_external_submission(submission, rejudge=rejudge, batch_rejudge=batch_rejudge)


def parse_score_percent(score_text):
    if score_text is None:
        return None
    text = str(score_text).strip()
    if not text:
        return None
    fraction = re.search(r'(-?\d+(?:\.\d+)?)\s*/\s*(-?\d+(?:\.\d+)?)', text)
    try:
        if fraction:
            value = float(fraction.group(1))
            total = float(fraction.group(2))
            if total <= 0:
                return None
            return max(0.0, min(100.0, value / total * 100.0))
        number = re.search(r'-?\d+(?:\.\d+)?', text)
        if not number:
            return None
        return max(0.0, min(100.0, float(number.group(0))))
    except (TypeError, ValueError):
        return None


def finalize_external_submission(submission, ext_sub, data):
    status_canonical = get_external_status_canonical(data)
    error_message = external_error_message(data)

    if external_result_is_submit_failed(data):
        status, result = 'IE', 'IE'
        error_message = error_message or _('External judge rejected this submission.')
    elif external_result_is_processing(data):
        logger.warning(
            'External finalize received non-final status: submission_id=%s system_status=%s canonical=%s',
            submission.id,
            _external_system_status(data),
            status_canonical or None,
        )
        return False
    elif status_canonical in STATUS_MAP:
        status, result = STATUS_MAP[status_canonical]
    elif error_message:
        logger.warning(
            'External finalize falling back to IE from errorMessage: submission_id=%s system_status=%s canonical=%s',
            submission.id,
            _external_system_status(data),
            status_canonical or None,
        )
        status, result = 'IE', 'IE'
    else:
        logger.warning(
            'External finalize received unsupported final status: submission_id=%s system_status=%s canonical=%s',
            submission.id,
            _external_system_status(data),
            status_canonical or None,
        )
        status, result = 'IE', 'IE'
        error_message = _('External judge returned an unsupported status.')

    problem = submission.problem
    score_text = get_external_score_text(data)
    score_percent = parse_score_percent(score_text)

    if result == 'AC' or (score_percent is not None and score_percent >= 100.0):
        status = 'D'
        result = 'AC'
        case_points = problem.points
    elif score_percent is not None and problem.partial:
        if status in ('IE', 'CE'):
            status = 'D'
            result = 'WA'
        case_points = round(score_percent / 100.0 * problem.points, 3)
        if case_points >= problem.points:
            status = 'D'
            result = 'AC'
    else:
        case_points = 0
    case_total = problem.points
    points = case_points
    if not problem.partial and points < problem.points:
        points = 0

    runtime_ms = data.get('runtimeMs')
    memory_kb = data.get('memoryKb')

    from django.db import transaction
    from judge.utils.streaks import consume_best_snapshot, record_completion
    with transaction.atomic():
        from judge.models import Problem
        problem = Problem.objects.select_for_update().get(pk=submission.problem_id)
        submission = Submission.objects.select_for_update().get(pk=submission.pk)
        submission.problem = problem
        if submission.status == 'AB':
            return True
        if not ExternalSubmission.objects.filter(pk=ext_sub.pk, submission_id=submission.pk,
                                                  pcd_submission_id=ext_sub.pcd_submission_id).exists():
            return False
        if score_text and score_text != ext_sub.pcd_score_text:
            ExternalSubmission.objects.filter(pk=ext_sub.pk).update(pcd_score_text=score_text, updated_at=timezone.now())
        streak_snapshot = consume_best_snapshot(submission)
        Submission.objects.filter(id=submission.id).update(
            batch_scoring=submission.batch_scoring,
            status=status,
            result=result,
            case_points=case_points,
            case_total=case_total,
            points=points,
            time=(runtime_ms / 1000.0) if runtime_ms is not None else None,
            memory=memory_kb,
            error=error_message if status in ('IE', 'CE') else None,
            judged_date=timezone.now(),
        )
        SubmissionTestCase.objects.filter(submission=submission).delete()
        submission.refresh_from_db()
        record_completion(submission, snapshot=streak_snapshot)
    _finish_submission_updates(submission)
    return True


def _finish_submission_updates(submission):
    from judge.caching import finished_submission
    from judge.judgeapi import _post_update_submission

    submission.update_contest(terminal_only=True)
    if submission.problem.is_public and not submission.problem.is_organization_private:
        submission.user._updating_stats_only = True
        submission.user.calculate_points()

    submission.problem._updating_stats_only = True
    submission.problem.update_stats()
    finished_submission(submission)
    _post_update_submission(submission, done=True)
    event.post('sub_%s' % submission.id_secret, {'type': 'grading-end'})
