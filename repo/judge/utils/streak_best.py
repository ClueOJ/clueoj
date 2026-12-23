"""Dispatch-time OJ bests. Only confirmed improvements become durable work."""
from collections import defaultdict
from datetime import date, timedelta
from itertools import groupby
from operator import itemgetter

from django.db import transaction
from django.db.models import Exists, Max, Q, Subquery
from django.utils import timezone

from judge.models import (Contest, ExamOfflineAttemptProblem, ExamOfflineSubmission, Problem, StreakContribution,
                          StreakEpoch, Submission)
from judge.utils.batch_scoring import scoring_dataset
from judge.utils.streaks import (eligible_problems, enabled, progress_generation, score_decimal, streak_day)
from judge.utils.subtask_scoring import cumulative_result_vector, cumulative_vector_points, validated_batch_vector


def _groups(problem):
    return {g['batch']: g for g in problem.subtask_score_config['full']}


def _vector(vector):
    return {str(n): points for n, points in vector.items()}


def score_rows(user_id, exclude_ids):
    return (Submission.visible.filter(user_id=user_id, status='D', points__isnull=False)
            .filter(Q(is_pretested=False) | Q(batch_scoring__pretests=[]))
            .filter(Q(contest_object_id=None) | Q(contest_object__offline_mode=False,
                                                 contest_object__has_hidden_subtasks=False))
            .exclude(pk__in=exclude_ids).order_by())


def best_scores(user_id, problems, exclude_ids):
    """One grouped MAX and one stream of validated batches for an entire reveal.

    Use the same full-result checks as cumulative_breakdown, including complete
    vectors, but avoid materializing all Submission objects and their JSON.
    """
    rows = score_rows(user_id, exclude_ids)
    scores = {}
    groups = {}
    revisions = Q()
    for problem in problems:
        if problem.subtask_score_state == 'ON':
            groups[problem.pk] = _groups(problem)
            revisions |= Q(problem_id=problem.pk, batch_scoring__cumulative_revision=problem.subtask_score_revision)
        else:
            scores[problem.pk] = '0'
    if scores:
        for row in rows.filter(problem_id__in=list(scores)).values('problem_id').annotate(best=Max('points')):
            scores[row['problem_id']] = str(score_decimal(row['best']))
    if groups:
        best = {pk: {n: 0 for n in layout} for pk, layout in groups.items()}
        batches = (rows.filter(revisions, batch_results__isnull=False).order_by('id')
                   .values_list('problem_id', 'id', 'batch_results__batch', 'batch_results__points',
                                'batch_results__total'))
        for (pk, _), results in groupby(batches.iterator(), itemgetter(0, 1)):
            vector = validated_batch_vector((row[2:] for row in results), groups[pk])
            if vector is not None:
                for n, points in vector.items():
                    best[pk][n] = max(points, best[pk][n])
        scores.update({pk: _vector(vector) for pk, vector in best.items()})
    return scores


def compare(problem, best, result):
    if problem.subtask_score_state != 'ON':
        before = score_decimal(best)
        after = max(before, score_decimal(result))
        return before, after, str(after)
    groups = _groups(problem)
    previous = {n: best[str(n)] for n in groups}
    merged = {n: max(previous[n], result[str(n)]) for n in groups}
    before = cumulative_vector_points(previous, groups, problem.points)
    after = cumulative_vector_points(merged, groups, problem.points)
    return score_decimal(before), score_decimal(after), _vector(merged)


def _eligible_epoch(submission, problem):
    epoch = StreakEpoch.objects.filter(pk=1, submission_id__lt=submission.pk, started_at__lte=submission.date)
    if submission.contest_object_id:
        epoch = epoch.filter(Exists(Contest.objects.filter(
            pk=submission.contest_object_id, offline_mode=False, has_hidden_subtasks=False)))
    # Both producers have the current Problem row under lock already.
    if not problem.is_public or problem.is_organization_private:
        return epoch.none()
    return epoch.filter(~Exists(Problem.organizations.through.objects.filter(problem_id=problem.pk)))


def prepare(submission, problem, metadata, offline):
    if problem.subtask_score_state not in ('OFF', 'ON'):
        return metadata
    epoch = _eligible_epoch(submission, problem)
    if not offline and problem.subtask_score_state == 'OFF':
        # An ordered LIMIT uses the existing (problem, user, points, time)
        # index to find MAX without scanning every score to check publication.
        scores = score_rows(submission.user_id, [submission.pk]).filter(problem_id=problem.pk)
        epoch = epoch.annotate(best=Subquery(scores.order_by('-points').values('points')[:1]))
    marker = epoch.first()
    if marker is None:
        return metadata
    metadata.update(version=3, eligible=True, generation=progress_generation(problem),
                    started_at=marker.started_at.isoformat())
    if offline:
        metadata['offline'] = True
    else:
        best = (str(score_decimal(marker.best)) if problem.subtask_score_state == 'OFF'
                else best_scores(submission.user_id, [problem], [submission.pk])[problem.pk])
        metadata.update(day=streak_day(submission.date).isoformat(), best=best)
    return metadata


def _award(user_id, problem, submission_id, day, best, result):
    before, after, merged = compare(problem, best, result)
    if after > before and day <= streak_day():
        StreakContribution.objects.create(user_id=user_id, problem_id=problem.pk, submission_id=submission_id,
                                          day=day, previous_points=before, points=after, day_due_at=timezone.now())
    return merged


def complete(submission, snapshot):
    """The caller owns the Problem and Submission locks and consumes the token."""
    problem = submission.problem
    if (not enabled() or submission.status != 'D' or scoring_dataset(submission) != 'full' or
            snapshot['generation'] != progress_generation(problem) or
            not _eligible_epoch(submission, problem).filter(started_at=snapshot['started_at']).exists()):
        return
    if problem.subtask_score_state == 'ON':
        if submission.batch_scoring.get('cumulative_revision') != problem.subtask_score_revision:
            return
        vector = cumulative_result_vector(submission, _groups(problem))
        if vector is None:
            return
        result = _vector(vector)
    else:
        result = str(score_decimal(submission.points))
    if snapshot.get('offline'):
        _offline_result(submission, snapshot['generation'], result)
    elif not submission.offline_hidden:
        _award(submission.user_id, problem, submission.pk, date.fromisoformat(snapshot['day']),
               snapshot['best'], result)


def _offline_result(submission, generation, result):
    # Never lock the attempt here. Reveal locks the same Submission before
    # reading its result, so either it will see this staging write or we see
    # the committed reveal state. Concurrent late callbacks serialize by row.
    entry = ExamOfflineSubmission.objects.filter(submission_id=submission.pk)
    item = entry.values_list('attempt_problem_id', 'submission__offline_hidden').first()
    if not item:
        return
    row_id, hidden = item
    if hidden:
        entry.update(streak_result={'generation': generation, 'result': result})
        return
    row = ExamOfflineAttemptProblem.objects.select_for_update().get(pk=row_id)
    state = row.streak_state
    if not state or generation != state['generation'] or submission.pk not in state['waiting']:
        return
    state['best'] = _award(submission.user_id, submission.problem, submission.pk, date.fromisoformat(state['day']),
                           state['best'], result)
    state['waiting'].remove(submission.pk)
    row.streak_state = state if state['waiting'] else None
    if not row.streak_state:
        row.streak_check_at = None
    row.save(update_fields=['streak_state', 'streak_check_at'])


def reveal(attempt, submission_ids):
    """Freeze the whole attempt before making any of its submissions visible."""
    locked = (Submission.objects.select_for_update().filter(pk__in=submission_ids).order_by('pk')
              .values_list('pk', 'status', 'batch_scoring'))
    waiting = {pk for pk, status, run in locked if status in Submission.IN_PROGRESS_GRADING_STATUS and
               (not (run or {}).get('dispatch_id') or (run.get('streak') or {}).get('eligible'))}
    attempt.revealed_at = timezone.now()
    if not enabled() or not submission_ids:
        return
    day = streak_day(attempt.revealed_at)
    entries = ExamOfflineSubmission.objects.filter(submission_id__in=submission_ids)
    by_problem = defaultdict(list)
    for entry in entries.order_by('submission_id'):
        if entry.streak_result or entry.submission_id in waiting:
            by_problem[entry.attempt_problem_id].append(entry)
    rows = list(attempt.problems.filter(pk__in=by_problem, problem__in=eligible_problems(),
                                        problem__subtask_score_state__in=('OFF', 'ON')).select_related('problem'))
    scores = best_scores(attempt.user_id, [row.problem for row in rows], submission_ids)
    pending = []
    for row in rows:
        generation = progress_generation(row.problem)
        best = scores[row.problem_id]
        late = []
        for entry in by_problem[row.pk]:
            if entry.submission_id in waiting:
                late.append(entry.submission_id)
            elif entry.streak_result['generation'] == generation:
                best = _award(attempt.user_id, row.problem, entry.submission_id, day,
                              best, entry.streak_result['result'])
        if late:
            row.streak_state = {'generation': generation, 'best': best, 'day': day.isoformat(), 'waiting': late}
            row.streak_check_at = attempt.revealed_at + timedelta(minutes=5)
            pending.append(row)
    if pending:
        ExamOfflineAttemptProblem.objects.bulk_update(pending, ['streak_state', 'streak_check_at'])
    entries.filter(streak_result__isnull=False).update(streak_result=None)


def prune_waiting_results(limit):
    """CE, IE, abort and superseded runs can end without a scoring callback."""
    now = timezone.now()
    with transaction.atomic():
        rows = list(ExamOfflineAttemptProblem.objects.select_for_update().filter(
            streak_check_at__lte=now).order_by('streak_check_at', 'pk')[:limit])
        if not rows:
            return
        ids = [pk for row in rows for pk in row.streak_state['waiting']]
        active = set(Submission.objects.filter(pk__in=ids, status__in=Submission.IN_PROGRESS_GRADING_STATUS,
                                              rejudged_date=None).values_list('pk', flat=True))
        for row in rows:
            waiting = [pk for pk in row.streak_state['waiting'] if pk in active]
            if waiting:
                row.streak_state['waiting'] = waiting
                row.streak_check_at = now + timedelta(minutes=5)
            else:
                row.streak_state = row.streak_check_at = None
        ExamOfflineAttemptProblem.objects.bulk_update(rows, ['streak_state', 'streak_check_at'])
