"""Token-authenticated JSON API for ClueOJ problem authoring."""

import json
import logging
from functools import wraps
from time import monotonic
from zipfile import BadZipFile

from django import forms
from django.conf import settings
from django.core.exceptions import RequestDataTooBig, ValidationError
from django.db import DatabaseError
from django.http import Http404, JsonResponse
from django.http.multipartparser import MultiPartParserError
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt

from judge.models import (MCPAction, Problem, ProblemDataManifest, ProblemGroup, ProblemInvocation, ProblemType,
                          Submission)
from judge.utils.authoring import (AuthoringConflict, apply_test_data, check_authoring_problem,
                                   check_authoring_problem_metadata, check_fields, configure_sources,
                                   create_problem_draft, update_problem_draft, update_test_checker)
from judge.utils.authoring_submission import (SUBMISSION_MAX_BYTES, SubmissionJudgeUnavailable, SubmissionQueueFull,
                                              create_practice_submission, read_case_page, read_solution_file,
                                              read_subtask_page)
from judge.utils.invocation_report import build_report
from judge.utils.invocations import create_invocation, full_layout
from judge.utils.mcp import find_token, record_request
from judge.utils.problem_data import ProblemDataError
from judge.utils.test_data_lock import unlock_tests
from judge.views.widgets import save_martor_image

logger = logging.getLogger(__name__)
IMAGE_UPLOAD_MAX_SIZE = 10 * 1024 * 1024
IMAGE_UPLOAD_EXTENSIONS = {'PNG': '.png', 'JPEG': '.jpg', 'GIF': '.gif'}


def error(status, code, message, *, details=None):
    return JsonResponse({'error': {'code': code, 'message': message, 'details': details}}, status=status)


def call_authoring_view(view, method, request, user, *args, **kwargs):
    if request.method != method:
        response = error(405, 'method_not_allowed', 'This endpoint requires %s.' % method)
        response['Allow'] = method
        return response
    try:
        return view(request, user, *args, **kwargs)
    except Http404:
        return error(404, 'not_found', 'The requested problem, invocation or submission was not found.')
    except RequestDataTooBig:
        return error(413, 'request_too_large', 'The request exceeds ClueOJ’s upload limits.')
    except (ValueError, RecursionError, MultiPartParserError):
        return error(400, 'invalid_request', 'The request payload is malformed.')
    except AuthoringConflict as exc:
        return error(409, 'conflict', exc.messages[0])
    except ValidationError as exc:
        details = exc.message_dict if hasattr(exc, 'error_dict') else exc.messages
        return error(400, 'validation_error', exc.messages[0], details=details)
    except BadZipFile:
        return error(400, 'invalid_zip', 'The archive is not a valid ZIP file.')
    except ProblemDataError as exc:
        return error(400, 'invalid_test_data', exc.message)
    except OSError:
        logger.exception('Could not access files for a ClueOJ authoring API operation')
        return error(409, 'files_unavailable', 'The files are busy or unavailable.')


def authoring_endpoint(method, action):
    def decorator(view):
        @csrf_exempt
        @never_cache
        @wraps(view)
        def dispatch(request, *args, **kwargs):
            start = monotonic()
            token = find_token(request.headers.get('X-ClueOJ-Authoring-Token', ''))
            if token is None:
                return error(401, 'invalid_token', 'A valid ClueOJ authoring token is required.')
            valid = token.is_valid_at(timezone.now())
            user = token.owner
            authenticated = bool(valid and user and user.is_active and user.is_superuser)
            status = 500
            try:
                if not valid:
                    response = error(401, 'invalid_token', 'The ClueOJ authoring token has expired or been revoked.')
                elif not authenticated:
                    response = error(403, 'superuser_required', 'An active superuser account is required.')
                elif action not in token.scopes:
                    response = error(403, 'scope_required', 'This authoring token does not allow that action.')
                else:
                    request.mcp_token = token
                    response = call_authoring_view(view, method, request, user, *args, **kwargs)
                status = response.status_code
                return response
            finally:
                try:
                    record_request(
                        token, action=action,
                        problem_code=getattr(request, 'mcp_problem_code', kwargs.get('code')),
                        invocation_id=getattr(request, 'mcp_invocation_id', kwargs.get('invocation_id')),
                        submission_id=getattr(request, 'mcp_submission_id', None),
                        status=status, duration_ms=round((monotonic() - start) * 1000), authenticated=authenticated,
                    )
                except DatabaseError:
                    logger.exception('Could not save authoring API request metadata')

        return dispatch
    return decorator


def json_body(request):
    if request.content_type != 'application/json':
        raise ValidationError('Send this request as application/json.')
    return json.loads(request.body)


def load_problem(code, *, check_problem=check_authoring_problem):
    problem = get_object_or_404(Problem, code=code)
    check_problem(problem)
    return problem


def describe_source(source):
    return {'id': source.pk, 'filename': source.filename, 'language': source.language.key if source.language else None,
            'overall': source.expected_overall, 'subtasks': source.expected_subtasks}


def describe_test_data(problem):
    manifest = ProblemDataManifest.objects.filter(problem=problem).first()
    data = getattr(problem, 'data_files', None)
    checker = data.checker if data else 'standard'
    try:
        args = json.loads(data.checker_args or '{}') if checker == 'bridged' else {}
    except ValueError:
        args = {}
    checker_type = args.get('type', 'default') if checker == 'bridged' and isinstance(args, dict) else None
    return {'locked': problem.is_locked, 'groups': full_layout(problem) or [],
            'checker': checker, 'checker_type': checker_type,
            'treat_checker_points_as_percentage': args.get('treat_checker_points_as_percentage', True)
            if checker_type == 'testlib' else None,
            'manifest_sha256': manifest.sha256 if manifest else None,
            'remote_ready': bool(manifest and manifest.sha256 and manifest.ready_sha256 == manifest.sha256)}


def describe_problem_metadata(problem):
    return {'code': problem.code, 'name': problem.name, 'description': problem.description,
            'group_id': problem.group_id, 'points': problem.points,
            'type_ids': list(problem.types.order_by('pk').values_list('pk', flat=True))}


@authoring_endpoint('GET', MCPAction.READ_TAXONOMY)
def list_taxonomy(request, user):
    return JsonResponse({
        'groups': list(ProblemGroup.objects.order_by('full_name', 'pk').values('id', 'name', 'full_name')),
        'types': list(ProblemType.objects.order_by('full_name', 'pk').values('id', 'name', 'full_name')),
    })


@authoring_endpoint('POST', MCPAction.UPLOAD_IMAGE)
def upload_image(request, user):
    if request.content_type != 'multipart/form-data' or request.POST or set(request.FILES) != {'image'}:
        raise ValidationError('Send one image file as multipart/form-data.')
    images = request.FILES.getlist('image')
    if len(images) != 1:
        raise ValidationError('Send one image file as multipart/form-data.')
    if images[0].size > IMAGE_UPLOAD_MAX_SIZE:
        raise RequestDataTooBig()
    image = forms.ImageField().clean(images[0])
    extension = IMAGE_UPLOAD_EXTENSIONS.get(image.image.format)
    if extension not in settings.MARTOR_UPLOAD_SAFE_EXTS:
        raise ValidationError('Upload a PNG, JPEG or GIF image.')
    image.name = 'image' + extension
    return JsonResponse({'url': save_martor_image(image)}, status=201)


@authoring_endpoint('POST', MCPAction.CREATE_DRAFT)
def create_draft(request, user):
    payload = json_body(request)
    if isinstance(payload, dict):
        request.mcp_problem_code = payload.get('code')
    problem = create_problem_draft(user, payload)
    return JsonResponse({**describe_problem_metadata(problem), 'is_public': problem.is_public,
                         'curators': list(problem.curators.order_by('user__username').values_list(
                             'user__username', flat=True))}, status=201)


@authoring_endpoint('GET', MCPAction.READ_DRAFT)
def get_draft(request, user, code):
    problem = load_problem(code, check_problem=check_authoring_problem_metadata)
    data = {**describe_problem_metadata(problem), 'pdf_url': problem.pdf_url}
    if not problem.is_mirror:
        data['test_data'] = describe_test_data(problem)
        data['sources'] = [describe_source(source) for source in problem.invocation_sources.select_related('language')]
    return JsonResponse(data)


@authoring_endpoint('PATCH', MCPAction.UPDATE_DRAFT)
def update_draft(request, user, code):
    problem = load_problem(code, check_problem=check_authoring_problem_metadata)
    problem = update_problem_draft(user, problem, json_body(request))
    return JsonResponse({**describe_problem_metadata(problem), 'pdf_url': problem.pdf_url})


@authoring_endpoint('POST', MCPAction.APPLY_TESTS)
def upload_tests(request, user, code):
    problem = load_problem(code)
    if (request.content_type != 'multipart/form-data' or
            not {'test_archive'} <= set(request.FILES) <= {'test_archive', 'custom_checker'} or
            not {'groups'} <= set(request.POST) <= {'groups', 'checker_settings'} or
            any(len(values) != 1 for _, values in (*request.FILES.lists(), *request.POST.lists()))):
        raise ValidationError('Send one test_archive file, one groups JSON value and optional checker settings.')
    options = json.loads(request.POST.get('checker_settings', '{}'))
    apply_test_data(problem, request.FILES['test_archive'], json.loads(request.POST['groups']),
                    options, request.FILES.get('custom_checker'))
    problem.refresh_from_db()
    return JsonResponse(describe_test_data(problem))


@authoring_endpoint('POST', MCPAction.APPLY_TESTS)
def edit_test_checker(request, user, code):
    problem = load_problem(code)
    custom_checker = None
    if request.content_type == 'multipart/form-data':
        if (set(request.FILES) != {'custom_checker'} or set(request.POST) != {'checker_settings'} or
                len(request.FILES.getlist('custom_checker')) != 1 or len(request.POST.getlist('checker_settings')) != 1):
            raise ValidationError('Send one custom_checker file and one checker_settings JSON value.')
        custom_checker = request.FILES['custom_checker']
        options = json.loads(request.POST['checker_settings'])
    else:
        options = json_body(request)
    update_test_checker(problem, options, custom_checker)
    problem.refresh_from_db()
    return JsonResponse(describe_test_data(problem))


@authoring_endpoint('POST', MCPAction.UNLOCK_TESTS)
def unlock_draft_tests(request, user, code):
    problem = load_problem(code)
    try:
        aborted = unlock_tests(problem.pk, check_problem=check_authoring_problem)
    except ValidationError as exc:
        raise AuthoringConflict(exc.messages) from exc
    return JsonResponse({'locked': False, 'aborted_submissions': aborted})


@authoring_endpoint('POST', MCPAction.ADD_SOURCES)
def add_sources(request, user, code):
    problem = load_problem(code)
    payload = json_body(request)
    check_fields(payload, required=('sources',))
    sources = configure_sources(user, problem, payload['sources'])
    return JsonResponse({'sources': [describe_source(source) for source in sources]}, status=201)


@authoring_endpoint('POST', MCPAction.RUN_INVOCATION)
def run(request, user, code):
    problem = load_problem(code)
    payload = json_body(request)
    check_fields(payload, required=('source_ids', 'request_key'))
    if not isinstance(payload['source_ids'], list):
        raise ValidationError('source_ids must be a list of source UUIDs.')
    invocation = create_invocation(user, problem, payload['source_ids'], payload['request_key'],
                                   check_problem=check_authoring_problem)
    request.mcp_invocation_id = invocation.pk
    return JsonResponse({'invocation_id': invocation.pk}, status=202)


@authoring_endpoint('GET', MCPAction.READ_REPORT)
def invocation_report(request, user, code, invocation_id):
    problem = load_problem(code)
    invocation = get_object_or_404(ProblemInvocation, problem=problem, pk=invocation_id)
    offset = forms.IntegerField(min_value=0).clean(request.GET.get('offset', '0'))
    limit = forms.IntegerField(min_value=0, max_value=200).clean(request.GET.get('limit', '0'))
    report = build_report(invocation)
    del report['sum_groups']
    rows = report.pop('rows')
    return JsonResponse({'invocation_id': invocation.pk, **report, 'rows': rows[offset:offset + limit],
                         'row_count': len(rows), 'offset': offset})


def describe_submission(submission, code):
    return {'submission_id': submission.pk, 'code': code, 'language': submission.language.key,
            'url': submission.get_absolute_url(), 'status': submission.status, 'done': submission.is_graded,
            'result': submission.result, 'points': submission.points, 'case_points': submission.case_points,
            'case_total': submission.case_total, 'time': submission.time, 'memory': submission.memory,
            'error': submission.error}


@authoring_endpoint('POST', MCPAction.SUBMIT_SOLUTION)
def submit_solution(request, user, code):
    if (request.content_type != 'multipart/form-data' or set(request.FILES) != {'source'} or
            set(request.POST) - {'request_key'} or len(request.FILES.getlist('source')) != 1 or
            len(request.POST.getlist('request_key')) > 1):
        raise ValidationError('Send one source file and an optional request_key UUID.')
    upload = request.FILES['source']
    if upload.size > SUBMISSION_MAX_BYTES:
        return error(413, 'request_too_large', 'The source file exceeds 64 KiB.')
    key, source = read_solution_file(upload)
    request_key = forms.UUIDField().clean(request.POST['request_key']) if 'request_key' in request.POST else None
    try:
        submission = create_practice_submission(request.mcp_token, code, key, source, request_key)
    except SubmissionQueueFull:
        return error(429, 'queue_full', 'Too many submissions are waiting to be judged.')
    except SubmissionJudgeUnavailable as exc:
        return error(503, 'judge_unavailable', str(exc))
    request.mcp_submission_id = submission.pk
    submission.refresh_from_db()
    return JsonResponse(describe_submission(submission, code), status=202)


@authoring_endpoint('GET', MCPAction.READ_SUBMISSION)
def submission_result(request, user, code, submission_id):
    submission = get_object_or_404(
        Submission.objects.select_related('language'), pk=submission_id, user__user=user,
        problem__code=code, problem__is_organization_private=False, mcp_submission__isnull=False,
    )
    request.mcp_submission_id = submission.pk
    data = describe_submission(submission, code)
    detail = forms.ChoiceField(choices=[(choice, choice) for choice in ('summary', 'subtasks', 'cases')]).clean(
        request.GET.get('detail', 'summary'),
    )
    batch_id = forms.IntegerField(min_value=0, max_value=2**31 - 1, required=False).clean(request.GET.get('batch_id'))
    if batch_id is not None and detail != 'cases':
        raise ValidationError('batch_id is only available with detail=cases.')
    if detail == 'summary':
        return JsonResponse(data)

    offset = forms.IntegerField(min_value=0, max_value=2**31 - 1).clean(request.GET.get('offset', '0'))
    limit = forms.IntegerField(min_value=1, max_value=200).clean(request.GET.get('limit', '100'))
    if detail == 'subtasks':
        rows, total = read_subtask_page(submission, offset, limit)
    else:
        rows, total = read_case_page(submission, offset, limit, batch_id)
    end = offset + len(rows)
    return JsonResponse({**data, detail: rows, 'offset': offset, 'limit': limit, 'total_count': total,
                         'next_offset': end if rows and end < total else None})
