from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.http import QueryDict
from django.urls import reverse
from django.utils.encoding import iri_to_uri

from judge.models import GeneralIssue, Problem


ISSUE_URL_LIMIT = GeneralIssue._meta.get_field('issue_url').max_length
# Only carry display filters into tickets. Arbitrary parameters may contain credentials or another URL.
ISSUE_FILTERS = frozenset((
    'category', 'day', 'language', 'order', 'organization', 'page', 'point_end', 'point_start',
    'problem', 'search', 'sort', 'status', 'type', 'user', 'year',
))


def _skip_report(path):
    section = path.lstrip('/').partition('/')[0]
    return (section in ('accounts', 'login', 'complete', 'disconnect', 'public-ranking') or
            path.rstrip('/').endswith('/tickets/new'))


def _issue_prefill(request, source):
    """Keep a bounded local page URL, never auth callbacks or another ticket form."""
    try:
        target = urlsplit(source)
    except ValueError:
        return ''
    if (target.scheme not in ('', 'http', 'https') or
            (target.netloc and target.netloc.lower() != request.get_host().lower())):
        return ''
    path = unquote(target.path)
    if not target.path.startswith('/') or path.startswith('//') or '\\' in path or _skip_report(path):
        return ''
    page = request.build_absolute_uri('/') + iri_to_uri(target.path[1:])
    if len(page) > ISSUE_URL_LIMIT:
        return ''
    if target.query and len(target.query) <= ISSUE_URL_LIMIT:
        query = urlencode([(k, v) for k, v in parse_qsl(target.query, keep_blank_values=True) if k in ISSUE_FILTERS])
        if query and len(page) + 1 + len(query) <= ISSUE_URL_LIMIT:
            return page + '?' + query
    return page


def _issue_ticket_url(prefill):
    return reverse('new_issue_ticket') + ('?issue_url=' + quote(prefill) if prefill else '')


def report_issue_url(request, problem=None):
    if _skip_report(request.path_info):
        return None
    if problem and request.resolver_match and request.resolver_match.view_name == 'problem_detail':
        return reverse('new_problem_ticket', args=[problem.code])
    return _issue_ticket_url(_issue_prefill(request, request.get_full_path()))


def clean_issue_ticket_path(request, path):
    """Normalize one ticket layer without following user-supplied redirects."""
    if '?' not in path or not path.startswith(reverse('new_issue_ticket') + '?'):
        return path
    query = QueryDict(path.partition('?')[2])
    prefill = _issue_prefill(request, query.get('issue_url', ''))
    if prefill and len(query) == 1 and query.getlist('issue_url') == [prefill]:
        return path
    return _issue_ticket_url(prefill)


def own_ticket_filter(profile_id):
    return Q(assignees__id=profile_id) | Q(user_id=profile_id)


def filter_visible_tickets(queryset, user):
    return queryset.filter(own_ticket_filter(user.profile.id) |
                           Q(content_type=ContentType.objects.get_for_model(Problem),
                             object_id__in=Problem.get_editable_problems(user))).distinct()
