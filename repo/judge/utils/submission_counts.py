from django.db import DEFAULT_DB_ALIAS, transaction
from django.db.models import Count, Q


COUNTED_SUBMISSIONS = Q(user__is_unlisted=False, offline_hidden=False)


def refresh_submission_counts(problem_ids, *, using=DEFAULT_DB_ALIAS):
    from judge.models import Problem, Submission

    problems = Problem.objects.using(using)
    with transaction.atomic(using=using):
        # Lock in the same order as judging. Inserts update their counter under
        # this lock, so a refresh cannot replace an increment with an old count.
        current = dict(problems.filter(pk__in=problem_ids).select_for_update().order_by('pk')
                       .values_list('pk', 'submission_count'))
        counts = dict(Submission.objects.using(using).filter(COUNTED_SUBMISSIONS, problem_id__in=current)
                      .order_by().values('problem_id').annotate(total=Count('pk'))
                      .values_list('problem_id', 'total'))
        changed = [Problem(pk=pk, submission_count=counts.get(pk, 0))
                   for pk, previous in current.items() if previous != counts.get(pk, 0)]
        problems.bulk_update(changed, ['submission_count'], batch_size=200)


def refresh_profile_submission_counts(profile_id, *, using=DEFAULT_DB_ALIAS):
    from judge.models import Submission

    problem_ids = (Submission.objects.using(using).filter(user_id=profile_id, offline_hidden=False)
                   .order_by().values('problem_id'))
    refresh_submission_counts(problem_ids, using=using)
