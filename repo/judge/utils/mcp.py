"""Credential storage and metadata-only auditing for the ClueOJ authoring API."""

import hashlib
import re
import secrets

from django.db.models import F, Q
from django.db.models.functions import Greatest
from django.utils import timezone

from judge.models.mcp import MCPAction, MCPRequestLog, MCPToken

TOKEN_PREFIX = 'clue_mcp_'
PROBLEM_CODE = re.compile(r'[a-z0-9_]{1,32}')


def secret_digest(secret):
    return hashlib.sha256(secret.encode('utf-8')).hexdigest()


def issue_token(token):
    secret = TOKEN_PREFIX + secrets.token_urlsafe(32)
    token.secret_digest = secret_digest(secret)
    token.save()
    return secret


def find_token(secret):
    if not secret.startswith(TOKEN_PREFIX) or len(secret) > 256 or not secret.isascii():
        return None
    return MCPToken.objects.select_related('owner').filter(secret_digest=secret_digest(secret)).first()


def safe_problem_code(value):
    return value if isinstance(value, str) and PROBLEM_CODE.fullmatch(value) else ''


def record_request(token, *, action, problem_code, invocation_id, status, duration_ms, authenticated,
                   submission_id=None):
    now = timezone.now()
    if authenticated:
        MCPToken.objects.filter(pk=token.pk).filter(
            Q(last_used_at__isnull=True) | Q(last_used_at__lt=now),
        ).update(last_used_at=now)

    actor = token.owner.username if token.owner_id else ''
    data = {
        'token': token,
        'actor_name': actor,
        'action': action,
        'problem_code': safe_problem_code(problem_code),
        'invocation_id': invocation_id,
        'submission_id': submission_id,
        'status_code': status,
        'first_called_at': now,
        'last_called_at': now,
        'total_duration_ms': duration_ms,
    }
    if action not in (MCPAction.READ_DRAFT, MCPAction.READ_REPORT, MCPAction.READ_TAXONOMY,
                      MCPAction.READ_SUBMISSION) or status != 200:
        MCPRequestLog.objects.create(**data)
        return

    hour = now.replace(minute=0, second=0, microsecond=0)
    identity = submission_id if action == MCPAction.READ_SUBMISSION else invocation_id
    key = secret_digest(f'{token.pk}:{actor}:{action}:{data["problem_code"]}:{identity}:{hour.isoformat()}')
    row, created = MCPRequestLog.objects.get_or_create(rollup_key=key, defaults=data)
    if not created:
        MCPRequestLog.objects.filter(pk=row.pk).update(
            last_called_at=Greatest(F('last_called_at'), now),
            request_count=F('request_count') + 1,
            total_duration_ms=F('total_duration_ms') + duration_ms,
        )
