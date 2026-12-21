from django import forms
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.template.response import TemplateResponse
from django.utils import timezone
from django.utils.cache import add_never_cache_headers
from django.utils.translation import gettext_lazy as _, ngettext

from judge.models.mcp import MCPAction, MCPRequestLog, MCPToken
from judge.utils.mcp import issue_token


class MCPAdmin(admin.ModelAdmin):
    def has_module_permission(self, request):
        return request.user.is_active and request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_delete_permission(self, request, obj=None):
        return False


class MCPTokenForm(forms.ModelForm):
    scopes = forms.MultipleChoiceField(
        label=_('Allowed actions'), choices=MCPAction.choices, widget=forms.CheckboxSelectMultiple,
    )

    class Meta:
        model = MCPToken
        fields = ('name', 'owner', 'expires_at', 'scopes')

    def clean_expires_at(self):
        expires_at = self.cleaned_data['expires_at']
        if expires_at <= timezone.now() and (self.instance._state.adding or 'expires_at' in self.changed_data):
            raise forms.ValidationError(_('Choose an expiry in the future.'))
        return expires_at


@admin.register(MCPToken)
class MCPTokenAdmin(MCPAdmin):
    form = MCPTokenForm
    change_list_template = 'admin/judge/mcptoken/change_list.html'
    list_display = ('name', 'owner', 'token_status', 'expires_at', 'last_used_at')
    list_select_related = ('owner',)
    search_fields = ('name', 'owner__username')
    readonly_fields = ('created_at', 'last_used_at', 'revoked_at')
    actions = ('revoke_tokens',)

    def has_add_permission(self, request):
        return self.has_module_permission(request)

    def has_change_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return ()
        return (*self.readonly_fields, 'owner')

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'owner':
            kwargs['queryset'] = get_user_model().objects.filter(is_active=True, is_superuser=True).order_by('username')
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    @admin.display(description=_('Status'))
    def token_status(self, obj):
        if obj.revoked_at is not None:
            return _('Revoked')
        if not obj.is_valid_at(timezone.now()):
            return _('Expired')
        if obj.owner is None or not (obj.owner.is_active and obj.owner.is_superuser):
            return _('Owner ineligible')
        return _('Active')

    @admin.action(permissions=['change'], description=_('Revoke selected MCP tokens'))
    def revoke_tokens(self, request, queryset):
        now = timezone.now()
        count = 0
        for token in queryset.filter(revoked_at__isnull=True):
            updated = MCPToken.objects.filter(pk=token.pk, revoked_at__isnull=True).update(revoked_at=now)
            if updated:
                count += 1
                self.log_change(request, token, _('Revoked MCP token.'))
        self.message_user(request, ngettext('%d MCP token revoked.', '%d MCP tokens revoked.', count) % count)

    def save_model(self, request, obj, form, change):
        if change:
            # Updates to policy must not overwrite a concurrent request's usage timestamp or a revocation.
            obj.save(update_fields=('name', 'expires_at', 'scopes'))
        else:
            request.mcp_issued_secret = issue_token(obj)

    def response_add(self, request, obj, post_url_continue=None):
        response = TemplateResponse(request, 'admin/judge/mcptoken/issued.html', {
            **self.admin_site.each_context(request),
            'title': _('MCP token created'),
            'opts': self.model._meta,
            'token': obj,
            'secret': request.mcp_issued_secret,
        })
        add_never_cache_headers(response)
        return response


@admin.register(MCPRequestLog)
class MCPRequestLogAdmin(MCPAdmin):
    list_display = ('last_called_at', 'actor_name', 'token', 'action', 'problem_code', 'invocation_id', 'submission_id',
                    'status_code', 'request_count', 'mean_duration_ms')
    list_select_related = ('token',)
    list_filter = ('action', 'status_code', ('token', admin.RelatedOnlyFieldListFilter))
    search_fields = ('actor_name', 'token__name', 'problem_code')
    date_hierarchy = 'last_called_at'
    fields = ('token', 'actor_name', 'action', 'problem_code', 'invocation_id', 'status_code',
              'submission_id', 'first_called_at', 'last_called_at', 'request_count', 'mean_duration_ms')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    @admin.display(description=_('Average duration (ms)'))
    def mean_duration_ms(self, obj):
        return round(obj.total_duration_ms / obj.request_count)
