"""Contest result settings. Validate the proposed configuration, never the display values."""
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils.translation import gettext_lazy as _


HIDDEN_BATCH = r'(^|,)\s*0*[1-9][0-9]*\s*(,|$)'


def public_links():
    from judge.models import ContestProblem
    return ContestProblem.objects.filter(problem__is_public=True)


def preload_public_problems(contests):
    """Populate the per-instance lookup in one query, including duplicate select_related objects."""
    flagged = [c for c in contests if c and (c.offline_mode or c.has_hidden_subtasks)]
    if flagged:
        public = set(public_links().filter(contest_id__in={c.pk for c in flagged})
                     .order_by().values_list('contest_id', flat=True).distinct())
        for contest in flagged:
            contest.has_public_problem = contest.pk in public


def unrestricted_results(*, submission=False):
    """SQL equivalent of the effective flags. Time and offline exam policies are independent."""
    if submission:
        clear = Q(contest_object_id=None) | Q(contest_object__offline_mode=False,
                                              contest_object__has_hidden_subtasks=False)
        contest_id = OuterRef('contest_object_id')
    else:
        clear = Q(offline_mode=False, has_hidden_subtasks=False)
        contest_id = OuterRef('pk')
    return clear | Q(Exists(public_links().filter(contest_id=contest_id)))


def check_result_settings(contest, has_public):
    if has_public and (contest.offline_mode or contest.has_hidden_subtasks):
        raise ValidationError(
            _('A contest with public problems cannot use offline mode or hidden subtasks. '
              'Turn off both options or remove all public problems.'),
            code='public_contest_results',
        )


@transaction.atomic
def validate_contest_problems(contest, problem_ids, original=None):
    """Lock problems before contests. Call inside the transaction saving the parent and inlines."""
    from judge.models import Contest, ContestProblem, Problem

    problem_ids = set(problem_ids)
    original = original or {}
    lock_ids = problem_ids.union(original.values())
    states = dict(Problem.objects.select_for_update().filter(pk__in=lock_ids).order_by('pk')
                  .values_list('pk', 'is_public'))
    if contest.pk:
        Contest.objects.select_for_update().only('pk').get(pk=contest.pk)
        current = dict(ContestProblem.objects.select_for_update().filter(contest_id=contest.pk)
                       .order_by('pk').values_list('pk', 'problem_id'))
        if current != original:
            raise ValidationError(_('The contest problems changed. Reload the page and try again.'))
    if not problem_ids.issubset(states):
        raise ValidationError(_('The contest problems changed. Reload the page and try again.'))
    check_result_settings(contest, any(states[pk] for pk in problem_ids))


def validate_publication(problem_ids):
    """Caller holds the problem locks. Include contests with concurrently changing flags."""
    from judge.models import Contest, ContestProblem

    links = ContestProblem.objects.filter(problem_id__in=problem_ids).order_by().values('contest_id')
    contests = Contest.objects.filter(pk__in=links).order_by('pk')
    flags = contests.select_for_update().values_list('offline_mode', 'has_hidden_subtasks')
    if any(offline or hidden for offline, hidden in flags):
        raise ValidationError(
            _('Turn off offline mode and hidden subtasks in all linked contests before making problems public.'),
            code='withheld_contest_results',
        )


def refresh_problem_contests(problem_ids):
    """After commit, refresh contests where the first/last public problem changed."""
    from judge.models import Contest
    from judge.tasks.contest import invalidate_contest_ranking, schedule_contest_rescore
    from judge.utils.conservative import invalidate

    other_public = public_links().filter(contest_id=OuterRef('pk')).exclude(problem_id__in=problem_ids)
    contests = (Contest.objects.filter(problems__pk__in=problem_ids).filter(~Exists(other_public))
                .filter(Q(offline_mode=True) | Q(has_hidden_subtasks=True) | Q(format_name='ioi16'))
                .only('pk', 'key', 'format_name').distinct())
    for contest in contests:
        invalidate(contest.pk, force=True)
        if contest.format_name == 'ioi16' and contest.contest_problems.filter(hidden_subtasks__regex=HIDDEN_BATCH).exists():
            schedule_contest_rescore(contest)
        else:
            invalidate_contest_ranking(contest.key)
