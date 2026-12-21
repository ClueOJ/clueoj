from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _


class MCPAction(models.TextChoices):
    CREATE_DRAFT = 'create_draft', _('Create draft')
    READ_DRAFT = 'read_draft', _('Read problem')
    READ_TAXONOMY = 'read_taxonomy', _('List problem groups and types')
    UPDATE_DRAFT = 'update_draft', _('Update problem metadata')
    UPLOAD_IMAGE = 'upload_image', _('Upload image')
    APPLY_TESTS = 'apply_tests', _('Apply test data')
    UNLOCK_TESTS = 'unlock_tests', _('Unlock test data')
    ADD_SOURCES = 'add_sources', _('Upload invocation sources')
    RUN_INVOCATION = 'run_invocation', _('Run invocation')
    READ_REPORT = 'read_report', _('Read invocation report')
    SUBMIT_SOLUTION = 'submit_solution', _('Submit solution')
    READ_SUBMISSION = 'read_submission', _('Read submission result')


def authoring_token_ttl():
    return getattr(settings, 'DMOJ_AUTHORING_TOKEN_TTL', 86400)


def authoring_token_expiry():
    return timezone.now() + timedelta(seconds=authoring_token_ttl())


class MCPToken(models.Model):
    name = models.CharField(_('name'), max_length=100)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, verbose_name=_('owner'), null=True, on_delete=models.SET_NULL)
    scopes = models.JSONField(_('allowed actions'), default=list)
    secret_digest = models.CharField(max_length=64, unique=True, editable=False)
    created_at = models.DateTimeField(_('created at'), auto_now_add=True)
    expires_at = models.DateTimeField(_('expires at'), default=authoring_token_expiry)
    last_used_at = models.DateTimeField(_('last used at'), null=True, blank=True)
    revoked_at = models.DateTimeField(_('revoked at'), null=True, blank=True)

    class Meta:
        verbose_name = _('MCP token')
        verbose_name_plural = 'MCP'
        ordering = ('-created_at', '-pk')

    def __str__(self):
        return self.name

    def is_valid_at(self, now):
        return self.revoked_at is None and self.expires_at > now


class MCPSubmission(models.Model):
    submission = models.OneToOneField('judge.Submission', on_delete=models.CASCADE, related_name='mcp_submission')
    token = models.ForeignKey(MCPToken, on_delete=models.PROTECT)
    request_key = models.UUIDField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('token', 'request_key'), name='mcp_submission_request_key')]


class MCPRequestLog(models.Model):
    token = models.ForeignKey(MCPToken, verbose_name=_('token'), on_delete=models.PROTECT)
    actor_name = models.CharField(_('account'), max_length=150, blank=True)
    action = models.CharField(_('action'), max_length=20, choices=MCPAction.choices)
    problem_code = models.CharField(_('problem code'), max_length=32, blank=True)
    invocation_id = models.UUIDField(_('invocation ID'), null=True, blank=True)
    submission_id = models.PositiveBigIntegerField(_('submission ID'), null=True, blank=True)
    status_code = models.PositiveSmallIntegerField(_('HTTP status'))
    first_called_at = models.DateTimeField(_('first request'))
    last_called_at = models.DateTimeField(_('last request'), db_index=True)
    request_count = models.PositiveIntegerField(_('requests'), default=1)
    total_duration_ms = models.PositiveBigIntegerField(_('total duration (ms)'))
    rollup_key = models.CharField(max_length=64, unique=True, null=True, editable=False)

    class Meta:
        verbose_name = _('MCP API request')
        verbose_name_plural = _('MCP API requests')
        ordering = ('-last_called_at', '-pk')

    def __str__(self):
        return '%s · %s · %s' % (self.token, self.get_action_display(), self.status_code)
