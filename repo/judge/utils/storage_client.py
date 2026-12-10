import base64
import hashlib
import hmac
import json
import logging
import threading
import time
import uuid

import requests
from django.conf import settings
from django.utils import timezone

logger = logging.getLogger('judge.storage')

DEFAULT_SCHEMA_VERSION = 1
READY_STATE_READY = 'ready'
READY_STATE_RESTORING = 'restoring'
READY_STATE_NOT_READY = 'not_ready'
READY_STATE_UNAVAILABLE = 'unavailable'

_service_token_lock = threading.Lock()
_service_token_cache = {'token': None, 'refresh_at': 0}


class StorageClientError(Exception):
    pass


def _base_url():
    return getattr(settings, 'STORAGE_SERVICE_BASE_URL', 'http://storage-web:2907/api/v1').rstrip('/')


def _token():
    secret = getattr(settings, 'STORAGE_CLUEOJ_SERVICE_SECRET', '')
    if secret:
        return _minted_service_token(secret)
    return getattr(settings, 'STORAGE_SERVICE_TOKEN', '')


def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _minted_service_token(secret):
    now = int(time.time())
    skew = int(getattr(settings, 'STORAGE_SERVICE_TOKEN_SKEW_SECONDS', 30))
    cached = _service_token_cache.get('token')
    if cached and int(_service_token_cache.get('refresh_at') or 0) > now + skew:
        return cached
    with _service_token_lock:
        cached = _service_token_cache.get('token')
        if cached and int(_service_token_cache.get('refresh_at') or 0) > now + skew:
            return cached
        ttl = max(60, int(getattr(settings, 'STORAGE_SERVICE_TOKEN_TTL_SECONDS', 300)))
        issuer = getattr(settings, 'STORAGE_SERVICE_ISSUER', 'clueoj-storage')
        audience = getattr(settings, 'STORAGE_SERVICE_AUDIENCE', 'clueoj-storage')
        subject = getattr(settings, 'STORAGE_SERVICE_SUBJECT', 'clueoj')
        scopes = getattr(settings, 'STORAGE_SERVICE_SCOPES', ('read', 'mutate', 'downloads:issue'))
        if isinstance(scopes, str):
            scopes = [scope.strip() for scope in scopes.split(',') if scope.strip()]
        header = {'alg': 'HS256', 'typ': 'JWT'}
        payload = {
            'iss': issuer,
            'aud': audience,
            'sub': subject,
            'iat': now,
            'nbf': now - skew,
            'exp': now + ttl,
            'kind': 'service',
            'role': 'storage-admin',
            'scopes': list(scopes),
        }
        signing_input = '%s.%s' % (
            _b64url(json.dumps(header, separators=(',', ':')).encode('utf-8')),
            _b64url(json.dumps(payload, separators=(',', ':')).encode('utf-8')),
        )
        signature = hmac.new(str(secret).encode('utf-8'), signing_input.encode('ascii'), hashlib.sha256).digest()
        token = '%s.%s' % (signing_input, _b64url(signature))
        _service_token_cache['token'] = token
        _service_token_cache['refresh_at'] = now + ttl - skew
        return token


def _timeout(*, reconcile=False):
    configured = float(getattr(settings, 'STORAGE_SERVICE_TIMEOUT', 10))
    if reconcile:
        read_timeout = float(getattr(settings, 'STORAGE_RECONCILE_TIMEOUT', configured))
    else:
        read_timeout = float(getattr(settings, 'STORAGE_REQUEST_TIMEOUT', min(10, configured)))
    return min(3, read_timeout), read_timeout


def _expected_schema_version():
    return getattr(settings, 'STORAGE_SERVICE_SCHEMA_VERSION', DEFAULT_SCHEMA_VERSION)


def expected_schema_version():
    return _expected_schema_version()


def _headers(request_id=None):
    headers = {
        'Authorization': f'Bearer {_token()}',
        'X-Storage-Audience': getattr(settings, 'STORAGE_SERVICE_AUDIENCE', 'clueoj-storage'),
        'X-Storage-Schema-Version': str(_expected_schema_version()),
        'Accept': 'application/json',
    }
    if request_id:
        headers['X-Request-ID'] = request_id
    return headers


def _json_headers(request_id=None):
    return {
        **_headers(request_id=request_id),
        'Content-Type': 'application/json',
    }


def _validate_schema(data):
    version = data.get('schema_version') or data.get('schemaVersion')
    if version is not None and int(version) != int(_expected_schema_version()):
        raise StorageClientError('storage schema version mismatch')


def problem_catalog_payload(problem):
    """Return storage catalog metadata for the current Problem contract."""
    if hasattr(problem, 'reporting_organization_id'):
        owner_id = problem.reporting_organization_id
    else:
        owner_id = problem.organizations.order_by('pk').values_list('pk', flat=True).first()
    return {
        'problem_pk': problem.pk,
        'external_id': str(problem.pk),
        'code': problem.code,
        'owner_organization_id': owner_id,
        'is_manually_managed': problem.is_manually_managed,
        'mirror_of_external_id': str(problem.mirror_of_id) if problem.mirror_of_id else None,
        'mirror_root_external_id': str(problem.mirror_root_id) if problem.mirror_root_id else None,
        'schema_version': _expected_schema_version(),
    }


def notify_problem_dirty(problem_id, code, mutation_id=None, catalog=None):
    """Non-blocking POST /api/v1/problems/<id>/dirty.

    Failure is non-fatal — the storage app watcher/reconcile will catch up.
    Only called when STORAGE_CATALOG_SYNC_ENABLED is True.
    """
    if not getattr(settings, 'STORAGE_CATALOG_SYNC_ENABLED', False):
        return
    if not _token():
        return
    if mutation_id is None:
        mutation_id = str(uuid.uuid4())
    try:
        resp = requests.post(
            f'{_base_url()}/problems/{problem_id}/dirty',
            headers={**_json_headers(request_id=mutation_id), 'Idempotency-Key': mutation_id},
            json={
                'problem_pk': problem_id,
                'external_id': str(problem_id),
                'code': code,
                'mutation_id': mutation_id,
                'schema_version': _expected_schema_version(),
                'catalog': catalog,
            },
            timeout=_timeout(),
        )
        if resp.status_code >= 400:
            logger.warning('Storage dirty notification for problem %s returned HTTP %s', problem_id, resp.status_code)
            resp.raise_for_status()
    except Exception:
        logger.warning('Failed to notify storage app of problem %s dirty: ', problem_id, exc_info=True)


def notify_problem_dirty_on_commit(problem, mutation_id=None):
    from django.db import transaction

    payload_problem_id = problem.pk
    payload_code = problem.code
    catalog = problem_catalog_payload(problem)
    transaction.on_commit(lambda: notify_problem_dirty(
        payload_problem_id, payload_code, mutation_id=mutation_id, catalog=catalog,
    ))


def notify_problem_deleted_on_commit(problem, mutation_id=None):
    from django.db import transaction

    payload_problem_id = problem.pk
    payload_code = problem.code
    catalog = {
        'problem_pk': problem.pk,
        'external_id': str(problem.pk),
        'code': problem.code,
        'owner_organization_id': getattr(problem, '_storage_organization_id_before_delete', None),
        'is_manually_managed': problem.is_manually_managed,
        'mirror_of_external_id': str(problem.mirror_of_id) if problem.mirror_of_id else None,
        'mirror_root_external_id': str(problem.mirror_root_id) if problem.mirror_root_id else None,
        'schema_version': _expected_schema_version(),
        'event_kind': 'delete',
        'catalog_state': 'deleted',
        'deleted': True,
        'deleted_at': timezone.now().isoformat(),
    }
    transaction.on_commit(lambda: notify_problem_dirty(
        payload_problem_id, payload_code, mutation_id=mutation_id, catalog=catalog,
    ))


def get_sync_changes(cursor=None, limit=500, until=None):
    """GET /api/v1/sync/changes — pull incremental catalog changes.

    Returns (changes, next_cursor, has_more) or (None, None, False) on error.
    """
    if not _token():
        return None, None, False
    params = {'limit': limit}
    if until:
        params['until'] = until
    if cursor:
        params['cursor'] = cursor
    try:
        request_id = str(uuid.uuid4())
        resp = requests.get(
            f'{_base_url()}/sync/changes',
            headers=_headers(request_id=request_id),
            params=params,
            timeout=_timeout(),
        )
        resp.raise_for_status()
        data = resp.json()
        _validate_schema(data)
        if 'changes' not in data or 'next_cursor' not in data or 'has_more' not in data:
            raise StorageClientError('storage changes response missing changes/next_cursor/has_more')
        changes = data['changes']
        if not isinstance(changes, list):
            raise StorageClientError('storage changes is not a list')
        return changes, data.get('next_cursor'), bool(data.get('has_more'))
    except Exception:
        logger.warning('Failed to fetch sync changes: ', exc_info=True)
        return None, None, False


def ensure_problem_ready(problem_id, idempotency_key=None):
    from judge.models import ProblemData

    if str(problem_id).isdigit() and ProblemData.objects.filter(
        problem_id=problem_id, tests_applied_empty=True, problem__is_manually_managed=False,
        problem__mirror_of__isnull=True,
    ).exclude(problem__external_problem__is_active=True).exists():
        return {'ready': False, 'state': READY_STATE_NOT_READY, 'status_code': None}
    if not _token():
        return {'ready': False, 'state': READY_STATE_UNAVAILABLE, 'status_code': None}
    try:
        request_id = idempotency_key or str(uuid.uuid4())
        resp = requests.post(
            f'{_base_url()}/problems/{problem_id}/ensure-ready',
            headers={**_json_headers(request_id=request_id), 'Idempotency-Key': request_id},
            json={'problem_external_id': str(problem_id), 'schema_version': _expected_schema_version()},
            timeout=_timeout(),
        )
        status_code = resp.status_code
        data = resp.json()
        if isinstance(data, dict):
            _validate_schema(data)
        else:
            data = {}
        status = str(data.get('status') or data.get('state') or '').lower()
        if status_code == 200 and (data.get('ready') is True or status == 'ready'):
            return {'ready': True, 'state': READY_STATE_READY, 'status_code': status_code, 'payload': data}
        if status_code == 202 or status in ('restoring', 'restore_pending', 'pending'):
            return {
                'ready': False,
                'state': READY_STATE_RESTORING,
                'status_code': status_code,
                'job_id': data.get('job_id') or data.get('jobId'),
                'payload': data,
            }
        if status_code == 409 and data.get('code') == 'ensure_ready_job_terminal' and data.get('retryable') is True:
            return {
                'ready': False,
                'state': READY_STATE_UNAVAILABLE,
                'status_code': status_code,
                'reset_idempotency': True,
                'payload': data,
            }
        if status_code == 409 and data.get('retryable') is True:
            return {
                'ready': False,
                'state': READY_STATE_UNAVAILABLE,
                'status_code': status_code,
                'payload': data,
            }
        if status_code == 409 or status in ('failed', 'error', 'missing', 'not_ready'):
            return {'ready': False, 'state': READY_STATE_NOT_READY, 'status_code': status_code, 'payload': data}
        if status_code >= 400:
            resp.raise_for_status()
        return {'ready': False, 'state': READY_STATE_UNAVAILABLE, 'status_code': status_code, 'payload': data}
    except Exception:
        logger.warning('Failed to ensure storage readiness for problem %s: ', problem_id, exc_info=True)
        return {'ready': False, 'state': READY_STATE_UNAVAILABLE, 'status_code': None}


def get_eviction_cutoff():
    from django.utils.dateparse import parse_datetime

    if not _token():
        return None
    try:
        response = requests.get(f'{_base_url()}/eviction-clock', headers=_headers(), timeout=_timeout())
        response.raise_for_status()
        return parse_datetime(response.json()['idle_before'])
    except (requests.RequestException, KeyError, TypeError, ValueError):
        logger.warning('Could not obtain storage eviction cutoff')
        return None


def request_problem_eviction(problem_id, idle_before, idempotency_key=None, dry_run=False):
    """Queue a guarded local eviction for a problem.

    The storage worker independently verifies that the problem was not
    accessed after ``idle_before``. A submission racing this request therefore
    cancels/fences the eviction instead of losing files during judge dispatch.
    Pass ``dry_run=True`` to preview what would be removed without deleting.
    """
    if not _token():
        return None
    request_id = idempotency_key or str(uuid.uuid4())
    try:
        resp = requests.post(
            f'{_base_url()}/problems/{problem_id}/evict',
            headers={**_json_headers(request_id=request_id), 'Idempotency-Key': request_id},
            json={
                'dry_run': dry_run,
                'force': True,
                'idle_before': idle_before.isoformat(),
                'reason': 'inactive_submissions',
                'schema_version': _expected_schema_version(),
            },
            timeout=_timeout(),
        )
        data = resp.json() if resp.content else {}
        if isinstance(data, dict):
            _validate_schema(data)
        if resp.status_code == 202:
            return data
        if resp.status_code == 409 and isinstance(data, dict) and data.get('retryable') is True:
            logger.info('Storage eviction for problem %s deferred: %s', problem_id, data.get('code'))
            return data
        resp.raise_for_status()
        return data
    except Exception:
        logger.warning('Failed to request local eviction for problem %s: ', problem_id, exc_info=True)
        return None


def request_download_url(problem_external_id, ttl_seconds=180, path=None):
    """POST /api/v1/downloads — request a short-TTL R2 presigned GET URL.

    Returns dict with 'url', 'expires_at' or None on error. When ``path`` is
    given (e.g. 'checker.cpp'), the presigned URL targets that single
    manifest file instead of the canonical archive.
    """
    if not _token():
        return None
    try:
        request_id = str(uuid.uuid4())
        payload = {
            'problem_external_id': str(problem_external_id),
            'ttl_seconds': ttl_seconds,
            'schema_version': _expected_schema_version(),
        }
        if path:
            payload['path'] = path
        resp = requests.post(
            f'{_base_url()}/downloads',
            headers={**_json_headers(request_id=request_id), 'Idempotency-Key': request_id},
            json=payload,
            timeout=_timeout(),
        )
        resp.raise_for_status()
        data = resp.json()
        _validate_schema(data)
        return data
    except Exception:
        logger.warning('Failed to request download URL for problem %s: ', problem_external_id, exc_info=True)
        return None


def request_download_urls(problem_external_id, paths, ttl_seconds=300):
    paths = list(dict.fromkeys(paths))
    if not paths:
        return {}
    if not _token():
        return None
    try:
        response = requests.post(
            f'{_base_url()}/downloads/batch',
            headers=_json_headers(request_id=str(uuid.uuid4())),
            json={'problem_external_id': str(problem_external_id), 'paths': paths, 'ttl_seconds': ttl_seconds},
            timeout=_timeout(),
        )
        response.raise_for_status()
        urls = response.json()
        if not isinstance(urls, dict) or set(urls) != set(paths):
            raise StorageClientError('Incomplete batch download response')
        for entry in urls.values():
            if not isinstance(entry, dict) or not entry.get('url'):
                raise StorageClientError('Invalid batch download entry')
        return urls
    except (requests.RequestException, ValueError, StorageClientError):
        logger.warning('Failed to issue batch download for problem %s', problem_external_id)
        return None


def get_active_jobs(job_types=('restore', 'evict', 'scan', 'snapshot'), limit=200):
    """GET /api/v1/jobs?state=pending|running — live queue of storage jobs.

    Returns the merged list of pending/running jobs filtered to
    ``job_types``, or None when the live endpoint is unavailable. Job
    conflicts are then resolved fail-open: the storage app still dedupes
    restore jobs server-side.
    """
    if not _token():
        return None
    jobs = []
    try:
        for state in ('pending', 'running'):
            resp = requests.get(
                f'{_base_url()}/jobs',
                headers=_headers(request_id=str(uuid.uuid4())),
                params={'state': state, 'limit': limit},
                timeout=_timeout(),
            )
            resp.raise_for_status()
            data = resp.json()
            _validate_schema(data)
            items = data.get('items')
            if not isinstance(items, list):
                raise StorageClientError('storage jobs response items is not a list')
            jobs.extend(item for item in items if isinstance(item, dict))
    except Exception:
        logger.warning('Failed to fetch active storage jobs: ', exc_info=True)
        return None
    return [job for job in jobs if not job_types or job.get('job_type') in job_types]


def get_recent_jobs(limit=200):
    """GET /api/v1/jobs — most recent jobs, newest first.

    The authoritative job history lets callers derive per-problem lock
    state (a restore that has not been cleared yet) without waiting for
    the periodic catalog sync. Returns None when unavailable.
    """
    if not _token():
        return None
    try:
        resp = requests.get(
            f'{_base_url()}/jobs',
            headers=_headers(request_id=str(uuid.uuid4())),
            params={'limit': limit},
            timeout=_timeout(),
        )
        resp.raise_for_status()
        data = resp.json()
        _validate_schema(data)
        items = data.get('items')
        if not isinstance(items, list):
            raise StorageClientError('storage jobs response items is not a list')
        return [job for job in items if isinstance(job, dict)]
    except Exception:
        logger.warning('Failed to fetch recent storage jobs: ', exc_info=True)
        return None


def get_job(job_id):
    """GET /api/v1/jobs/<id> — poll a single storage job.

    Returns the job dict (with 'state') or None on error/404.
    """
    if not _token():
        return None
    try:
        resp = requests.get(
            f'{_base_url()}/jobs/{job_id}',
            headers=_headers(request_id=str(uuid.uuid4())),
            timeout=_timeout(),
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = resp.json()
        _validate_schema(data)
        if not isinstance(data, dict):
            raise StorageClientError('storage job response must be an object')
        return data
    except Exception:
        logger.warning('Failed to fetch storage job %s: ', job_id, exc_info=True)
        return None


def get_dashboard_summary():
    """GET /api/v1/dashboard/summary — live storage totals.

    The storage app is authoritative for folder scans and immutable R2
    snapshot totals. Returns None when the live endpoint is unavailable
    (network, 404, other non-auth 4xx). Older apps may omit newer keys;
    callers must fall back per field. Auth and 5xx are not swallowed.
    """
    if not _token():
        return None
    try:
        resp = requests.get(
            f'{_base_url()}/dashboard/summary',
            headers=_headers(request_id=str(uuid.uuid4())),
            timeout=_timeout(),
        )
    except Exception:
        logger.warning('Failed to fetch storage dashboard summary: ', exc_info=True)
        return None
    if resp.status_code in (401, 403) or resp.status_code >= 500:
        error = StorageClientError('storage dashboard summary HTTP %s' % resp.status_code)
        try:
            resp.raise_for_status()
        except Exception as exc:
            raise error from exc
        raise error
    if not resp.ok:
        logger.warning(
            'Failed to fetch storage dashboard summary: HTTP %s', resp.status_code,
        )
        return None
    data = resp.json()
    if not isinstance(data, dict):
        raise StorageClientError('dashboard summary response must be an object')
    _validate_schema(data)
    return data


def get_storage_volumes():
    """GET /api/v1/storage/volumes — get volume metrics for system status."""
    if not _token():
        return None
    try:
        resp = requests.get(
            f'{_base_url()}/storage/volumes',
            headers=_headers(request_id=str(uuid.uuid4())),
            timeout=_timeout(),
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):
            _validate_schema(data)
            if 'items' in data:
                items = data.get('items')
                if not isinstance(items, list):
                    raise StorageClientError('storage volumes envelope items is not a list')
                return items
            if any(key in data for key in ('total_bytes', 'free_bytes', 'available_bytes')):
                return [data]
            raise StorageClientError('storage volumes response missing items')
        if isinstance(data, list):
            return data
        raise StorageClientError('storage volumes response must be an envelope or list')
    except Exception:
        logger.warning('Failed to fetch storage volumes: ', exc_info=True)
        return None


def get_organization_usage(organization_external_id):
    """GET /api/v1/organizations/<id>/usage — authoritative org quota/accounting."""
    if not _token():
        return None
    try:
        resp = requests.get(
            f'{_base_url()}/organizations/{organization_external_id}/usage',
            headers=_headers(request_id=str(uuid.uuid4())),
            timeout=_timeout(),
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):
            _validate_schema(data)
            return data
        raise StorageClientError('organization usage response must be an object')
    except Exception:
        logger.warning('Failed to fetch organization usage for %s: ', organization_external_id, exc_info=True)
        return None

def get_deleted_problems(cursor=None, limit=100):
    """GET /api/v1/problems?catalog_state=deleted — deleted problems (tombstones).
    The storage app keeps tombstones after an OJ problem is deleted; snapshots
    on R2 remain until retention collects them. Returns (items, next_cursor,
    has_more) or (None, None, False) on error.
    """
    if not _token():
        return None, None, False
    params = {'catalog_state': 'deleted', 'limit': limit}
    if cursor:
        params['cursor'] = cursor
    try:
        resp = requests.get(
            f'{_base_url()}/problems',
            headers=_headers(request_id=str(uuid.uuid4())),
            params=params,
            timeout=_timeout(),
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):
            _validate_schema(data)
            if 'items' not in data:
                raise StorageClientError('deleted problems response missing items')
            return data.get('items') or [], data.get('next_cursor'), bool(data.get('has_more'))
        raise StorageClientError('deleted problems response must be an object')
    except Exception:
        logger.warning('Failed to fetch deleted problems: ', exc_info=True)
        return None, None, False

def get_audit_events(actor=None, action=None, problem_id=None, from_dt=None, to_dt=None, cursor=None, limit=100):
    """GET /api/v1/audit-events — storage activity log (scan/snapshot/evict/download...).

    ``from_dt``/``to_dt`` accept datetimes or RFC3339 strings and bound
    ``created_at`` inclusively. Returns (items, next_cursor, has_more) or
    (None, None, False) on error.
    """
    if not _token():
        return None, None, False
    params = {'limit': limit}
    if actor:
        params['actor'] = actor
    if action:
        params['action'] = action
    if problem_id is not None:
        params['problem_id'] = str(problem_id)
    if from_dt is not None:
        params['from'] = from_dt if isinstance(from_dt, str) else from_dt.isoformat()
    if to_dt is not None:
        params['to'] = to_dt if isinstance(to_dt, str) else to_dt.isoformat()
    if cursor:
        params['cursor'] = cursor
    try:
        resp = requests.get(
            f'{_base_url()}/audit-events',
            headers=_headers(request_id=str(uuid.uuid4())),
            params=params,
            timeout=_timeout(),
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):
            _validate_schema(data)
            if 'items' not in data:
                raise StorageClientError('audit events response missing items')
            return data.get('items') or [], data.get('next_cursor'), bool(data.get('has_more'))
        raise StorageClientError('audit events response must be an object')
    except Exception:
        logger.warning('Failed to fetch audit events: ', exc_info=True)
        return None, None, False


def get_problem_files(problem_external_id, cursor=None, limit=200):
    """GET /api/v1/problems/<id>/files — per-file test data of latest READY snapshot.

    Returns the response dict (items + snapshot metadata + pagination) or None
    on error. Empty manifest (no snapshot yet) is still a valid dict response.
    """
    if not _token():
        return None
    params = {'limit': limit}
    if cursor:
        params['cursor'] = cursor
    try:
        resp = requests.get(
            f'{_base_url()}/problems/{problem_external_id}/files',
            headers=_headers(request_id=str(uuid.uuid4())),
            params=params,
            timeout=_timeout(),
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):
            _validate_schema(data)
            if 'items' not in data:
                raise StorageClientError('problem files response missing items')
            return data
        raise StorageClientError('problem files response must be an object')
    except Exception:
        logger.warning('Failed to fetch problem files for %s: ', problem_external_id, exc_info=True)
        return None


def reconcile_catalog(problems=None):
    """POST /api/v1/catalog/problems:reconcile — trigger full catalog reconciliation."""
    if not _token():
        return None
    def send(path, payload):
        request_id = str(uuid.uuid4())
        response = requests.post(
            f'{_base_url()}/catalog/{path}',
            headers={**_json_headers(request_id=request_id), 'Idempotency-Key': request_id},
            json=payload,
            timeout=_timeout(reconcile=True),
        )
        response.raise_for_status()
        return response.json()

    try:
        started_at = timezone.now().isoformat()
        rows = [problem_catalog_payload(problem) for problem in problems or ()]
        # Roots must exist before a mirror referencing them crosses a page boundary.
        by_id = {row['external_id']: row for row in rows}
        ordered = []
        emitted = set()
        def emit(row, visiting):
            key = row['external_id']
            if key in emitted:
                return
            if key in visiting:
                raise StorageClientError('Cycle in catalog mirror relationships')
            parent = by_id.get(row['mirror_of_external_id'])
            if parent:
                emit(parent, visiting | {key})
            ordered.append(row)
            emitted.add(key)

        for row in rows:
            emit(row, set())
        scheduled = 0
        for start in range(0, len(ordered), 250):
            result = send('reconcile/page', {'problems': ordered[start:start + 250]})
            scheduled += result['scheduled_backups']
        result = send('reconcile/complete', {
            'external_ids': list(by_id), 'started_at': started_at,
        })
        return {'discovered': len(rows), 'present': len(rows), 'missing': result['missing'],
                'orphan': 0, 'mirror': 0, 'scheduled_backups': scheduled}
    except Exception:
        logger.warning('Failed to trigger catalog reconcile: ', exc_info=True)
        return None
