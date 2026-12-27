"""Projection of one live contest. No per-board scoring or testcase payloads."""
from collections import defaultdict
from datetime import timezone
from itertools import islice

from django.db import transaction
from django.db.models import BooleanField, ExpressionWrapper, Q

from judge.models import Contest, ContestSubmission, SubmissionBatchResult, SubmissionTestCase


def utc(value):
    return value.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z') if value else None


def metadata(contest):
    fmt = contest.format
    config = {key: fmt.config[key] for key in getattr(fmt, 'config_defaults', {})}
    yield ('contest', contest.pk), dict(
        name=contest.name, start_at=utc(contest.start_time), end_at=utc(contest.end_time),
        time_limit_seconds=contest.time_limit.total_seconds() if contest.time_limit is not None else None,
        format_name=contest.format_name, format_config=config, points_precision=contest.points_precision,
        frozen_last_minutes=contest.frozen_last_minutes, scoreboard_visibility=contest.scoreboard_visibility,
        publish_not_before=utc(contest.start_time), show_number_of_submission=contest.show_number_of_submission,
        run_pretests_only=contest.run_pretests_only, has_hidden_subtasks=contest.effective_hidden_subtasks,
        offline_mode=contest.effective_offline_mode,
    )
    hidden = fmt.get_hidden_subtasks()
    problems = contest.contest_problems.order_by('order', 'pk').values(
        'id', 'order', 'points', 'partial', 'problem__partial', 'problem__code', 'is_pretested', 'max_submissions')
    for index, p in enumerate(problems):
        yield ('problem', p['id']), dict(
            order=p['order'], label=contest.get_label_for_problem(index), code=p['problem__code'], points=p['points'],
            contest_partial=p['partial'], problem_partial=p['problem__partial'], is_pretested=p['is_pretested'],
            max_submissions=p['max_submissions'],
            hidden_batches=sorted(n for n in hidden.get(str(p['id']), []) if n > 0),
        )


def participants(contest, ids=None):
    users = contest.users.filter(virtual=0).select_related('user__user').only(
        'id', 'contest_id', 'virtual', 'is_disqualified', 'real_start', 'user__user__username',
        'user__rating', 'user__display_rank', 'user__username_display_override')
    if ids is not None:
        users = users.filter(pk__in=ids)
    for p in users:
        profile = p.user
        yield ('participation', p.pk), dict(
            profile_id=p.user_id, username=profile.username, display_name=profile.display_name,
            rating_css_class=profile.css_class, virtual=p.virtual, pre_registered=p.pre_registered,
            start_at=utc(p.start), end_at=utc(p.end_time), is_disqualified=p.is_disqualified,
        )


def batches_for(rows):
    ids = [row.submission_id for row in rows if row.submission.status == 'D']
    grouped = defaultdict(dict)
    for sid, number, mode, points, total in SubmissionBatchResult.objects.filter(
            submission_id__in=ids).values_list('submission_id', 'batch', 'scoring_type', 'points', 'total'):
        grouped[sid][number] = dict(id=number, mode=mode, points=points, total=total, verdict=None)
    legacy = {row.submission_id for row in rows if row.legacy and row.submission_id not in grouped}
    # Same order and first non-AC rule as submission.get_statuses. The text columns are never read.
    cases = SubmissionTestCase.objects.filter(submission_id__in=ids).order_by('submission_id', 'case')
    for sid, number, status, points, total in cases.values_list('submission_id', 'batch', 'status', 'points', 'total'):
        number = number or 0
        if sid in legacy:
            batch = grouped[sid].setdefault(number, dict(id=number, mode='sum', points=0, total=0, verdict=None))
            batch['points'] += points or 0
            batch['total'] += total or 0
        else:
            batch = grouped[sid].get(number)
        if batch and number and batch['verdict'] in (None, 'AC'):
            batch['verdict'] = status
    return grouped, legacy


def submissions(contest, ids=None):
    query = ContestSubmission.objects.filter(
        participation__contest=contest, participation__virtual=0, problem__contest=contest,
    ).select_related('submission__language').only(
        'submission_id', 'participation_id', 'problem_id', 'points', 'is_pretest',
        'submission__date', 'submission__judged_date', 'submission__rejudged_date', 'submission__language__key',
        'submission__status', 'submission__result', 'submission__case_points', 'submission__case_total',
        'submission__time', 'submission__memory',
    ).annotate(legacy=ExpressionWrapper(Q(submission__batch_scoring__isnull=True), output_field=BooleanField()))
    if ids is not None:
        query = query.filter(submission_id__in=ids)
    it = query.order_by('submission_id').iterator(chunk_size=500)
    while rows := list(islice(it, 500)):
        grouped, legacy = batches_for(rows)
        for cs in rows:
            s = cs.submission
            batches = grouped.get(s.pk, {})
            source = 'none' if s.status != 'D' else 'unavailable'
            if batches:
                source = 'legacy_sum' if s.pk in legacy else 'finalized'
            yield ('submission', s.pk), dict(
                participation_id=cs.participation_id, contest_problem_id=cs.problem_id, submitted_at=utc(s.date),
                judged_at=utc(s.judged_date), rejudged_at=utc(s.rejudged_date), language=s.language.key,
                status=s.status, result=s.result, contest_points=cs.points, case_points=s.case_points,
                case_total=s.case_total, runtime_seconds=s.time, memory_kib=s.memory, is_pretest=cs.is_pretest,
                batch_source=source, batches=[batches[i] for i in sorted(batches)],
            )


def record(key, data):
    if data is None:
        return dict(entity=key[0], id=key[1], op='delete')
    return dict(entity=key[0], id=key[1], op='upsert', data=data)


class Source:
    def __init__(self, contest_id):
        self.contest_id = contest_id
        self.rows = {}

    @transaction.atomic
    def refresh(self, changes):
        full = not self.rows or 'refresh' in changes
        if not full and not changes:
            return []
        contest = Contest.objects.defer('description', 'csv_ranking', 'access_code', 'ranking_access_code').get(
            pk=self.contest_id)
        if not full:
            target = {'p': set(), 's': set()}
            for change in changes:
                kind, pk = change.split(':')
                target[kind].add(int(pk))
            attempts = dict(submissions(contest, target['s']))
            target['p'].update(row['participation_id'] for row in attempts.values()
                               if ('participation', row['participation_id']) not in self.rows)
            delta = dict(participants(contest, target['p']))
            # A join may also be a return from spectator mode. Only recover this person's history.
            joined = [pk for kind, pk in delta if (kind, pk) not in self.rows]
            if joined:
                history = ContestSubmission.objects.filter(participation_id__in=joined).values_list(
                    'submission_id', flat=True)
                attempts.update(submissions(contest, set(history) - target['s']))
            delta.update(attempts)
            for sid in target['s']:
                delta.setdefault(('submission', sid), None)
            # Reconcile removals and problem list changes together with all references.
            full = any(('participation', pk) in self.rows and ('participation', pk) not in delta
                       for pk in target['p']) or any(('problem', row['contest_problem_id']) not in self.rows
                                                   for row in attempts.values())
        if full:
            delta = dict(metadata(contest))
            delta.update(participants(contest))
            delta.update(submissions(contest))
            for key in self.rows.keys() - delta.keys():
                delta[key] = None
        updates = []
        for key, data in delta.items():
            old = self.rows.get(key)
            if data == old:
                continue
            if data is None:
                self.rows.pop(key)
            else:
                self.rows[key] = data
            updates.append(record(key, data))
        return updates
