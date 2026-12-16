from datetime import timedelta, timezone as datetime_timezone

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext_lazy as _


ORGANIZATION_TIMEZONE = datetime_timezone(timedelta(hours=7))


class OrganizationContestDurationError(ValidationError):
    pass


def validate_organization_contest_duration(start_time, end_time, organizations, *, previous_duration=None):
    if start_time is None or end_time is None:
        return

    duration = end_time - start_time
    if previous_duration is not None and duration <= previous_duration:
        return

    limit = settings.VNOJ_FREE_ORGANIZATION_CONTEST_DURATION_LIMIT
    if (duration > timedelta(days=limit)
            and any(organization.is_free_plan for organization in organizations)):
        raise OrganizationContestDurationError(
            _('Contests in free organizations cannot last longer than %(days)d days.'),
            code='free_organization_contest_duration_too_long', params={'days': limit},
        )


def organization_today():
    return timezone.localdate(timezone=ORGANIZATION_TIMEZONE)


def default_paid_until():
    # New organizations start on the free plan.
    return organization_today() - timedelta(days=1)


def get_organization_code_prefix(organization_slug):
    return ''.join(x for x in organization_slug.lower() if x.isalpha()) + '_'


def get_organization_problem_code_prefix(organization_slug):
    return ''.join(x for x in organization_slug.lower() if x.isalnum()) + '_'


def has_organization_code_prefix(code, organization_slug):
    return code.startswith(get_organization_code_prefix(organization_slug))
