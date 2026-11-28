"""Shared admission quota for ordinary submissions and batch submissions."""
from django.conf import settings

from judge.models import Submission


def submission_queue_full(profile, *, contest=None):
    """Call under the Profile row lock, with the validated destination contest.

    The destination selects the limit; unfinished submissions across the entire
    site consume it, including hidden submissions but excluding admin rejudges.
    """
    if profile.user.has_perm('judge.spam_submission'):
        return False
    limit = settings.DMOJ_SUBMISSION_LIMIT
    if contest is not None and contest.max_pending_submissions is not None:
        limit = contest.max_pending_submissions
    return Submission.objects.filter(user=profile, rejudged_date__isnull=True).exclude(
        status__in=['D', 'IE', 'CE', 'AB'],
    ).count() >= limit
