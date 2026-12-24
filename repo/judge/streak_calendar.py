"""Calendar selection and the opt-in, warm-cache shortcut for anonymous requests."""
import logging
import re
from datetime import date

from django.conf import settings
from django.core.cache.backends.locmem import LocMemCache
from django.core.exceptions import MiddlewareNotUsed
from django.utils import translation
from django.utils.cache import add_never_cache_headers
from django.utils.translation import gettext as _

from judge.middleware import FinalNotFoundResponse
from judge.models import StreakEpoch
from judge.utils.streaks import enabled, streak_day


# The cutover is a one-time operation. Only the view populates this process-local cache.
_calendar_cache = LocMemCache('streak-calendar-epoch', {})
_logger = logging.getLogger(__name__)
_HOSTS = {'oj.clue.edu.vn': 'oj', 'oj.clue.id.vn': 'id'}
_PATH = re.compile(r'/user/[A-Za-z0-9_-][A-Za-z0-9_.-]{0,149}/streaks/?')
_QUERY = re.compile(r'(?:year=([0-9]{4})&day=([0-9]{4}-[0-9]{2}-[0-9]{2})|'
                    r'day=([0-9]{4}-[0-9]{2}-[0-9]{2})&year=([0-9]{4}))')


def calendar_selection(raw_year, raw_day, today):
    try:
        year = int(raw_year)
    except ValueError:
        year = today.year
    year = max(1971, min(today.year, year))
    try:
        selected = date.fromisoformat(raw_day)
    except ValueError:
        selected = None
    if selected and (selected.year != year or selected > today):
        selected = None
    return year, selected


def first_streak_day(*, cached_only=False):
    first_day = _calendar_cache.get('first_day')
    if first_day is None and not cached_only:
        started_at = StreakEpoch.objects.filter(pk=1).values_list('started_at', flat=True).first()
        if started_at is not None:
            first_day = streak_day(started_at)
            _calendar_cache.set('first_day', first_day, timeout=300)
    return first_day


def no_streak_data():
    return FinalNotFoundResponse(_('No streak data yet'), content_type='text/plain; charset=utf-8')


def _early_response(request):
    # Match LocaleMiddleware, SessionMiddleware, never_cache and the outer response headers.
    with translation.override(translation.get_language_from_request(request)):
        response = no_streak_data()
        response['Content-Language'] = translation.get_language()
    add_never_cache_headers(response)
    response['Vary'] = 'Accept-Language, Cookie'
    response['X-Frame-Options'] = settings.X_FRAME_OPTIONS.upper()
    response['Content-Length'] = str(len(response.content))
    return response


class StreakCalendarMiddleware:
    """Only skip the normal stack for a canonical date known to precede tracking."""

    def __init__(self, get_response):
        self.get_response = get_response
        self.limits = {}
        config = settings.STREAK_CALENDAR_EARLY_404
        if (not isinstance(config, dict) or not enabled() or not settings.APPEND_SLASH or settings.PREPEND_WWW
                or settings.DISALLOWED_USER_AGENTS or 'oj' not in settings.VNOJ_IGNORED_ORGANIZATION_SUBDOMAINS):
            raise MiddlewareNotUsed
        for host in _HOSTS:
            try:
                limit = date.fromisoformat(config.get(host, ''))
            except (TypeError, ValueError):
                continue
            if limit.isoformat() == config[host]:
                self.limits[host] = limit
        if not self.limits:
            raise MiddlewareNotUsed

    def __call__(self, request):
        path = request.path_info
        if not path.startswith('/user/') or not _PATH.fullmatch(path):
            return self.get_response(request)
        meta = request.META
        host = meta.get('HTTP_HOST')
        limit = self.limits.get(host)
        raw = meta.get('QUERY_STRING', '')
        if (not limit or request.method not in ('GET', 'HEAD') or not request.is_secure()
                or meta.get('HTTP_COOKIE') or meta.get('HTTP_AUTHORIZATION') or not enabled()
                or meta.get('REQUEST_URI') != path + '?' + raw
                or request.get_host() != host):
            return self.get_response(request)

        # Both orders have exactly two ASCII fields. Avoid constructing a QueryDict.
        match = _QUERY.fullmatch(raw)
        if not match:
            return self.get_response(request)
        raw_year, raw_day = match[1] or match[4], match[2] or match[3]
        today = streak_day()
        year, day = calendar_selection(raw_year, raw_day, today)
        # The view can clamp the year or ignore a malformed day. Never shortcut those cases.
        if day is None or str(year) != raw_year or day >= limit:
            return self.get_response(request)
        first = first_streak_day(cached_only=True)
        if first is None:
            state = 'cold'
        elif first > today or limit not in (first, first.replace(month=1, day=1)):
            state = 'mismatch'
        else:
            state = 'warm'

        # Optional rollout diagnostics. Only fixed categories, no request values.
        if _logger.isEnabledFor(logging.INFO):
            _logger.info('streak_calendar %s %s %s %s', _HOSTS[host], state,
                         'prior' if year < limit.year else 'cutoff', 'slash' if path.endswith('/') else 'bare')
        if state == 'warm':
            return _early_response(request)
        return self.get_response(request)
