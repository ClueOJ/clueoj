from contextlib import nullcontext

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.forms import ModelForm
from django.http import Http404
from django.shortcuts import redirect
from django.urls import reverse_lazy
from django.utils.html import format_html
from django.utils.translation import gettext, gettext_lazy as _, ngettext
from reversion.admin import VersionAdmin

from judge.models import Organization
from judge.utils.organization_slug import OrganizationSlugError, organization_slug_edit, organization_slug_taken
from judge.widgets import AdminHeavySelect2MultipleWidget, AdminMartorWidget


class OrganizationForm(ModelForm):
    class Meta:
        widgets = {
            'admins': AdminHeavySelect2MultipleWidget(data_view='profile_select2'),
            'about': AdminMartorWidget(attrs={'data-markdownfy-url': reverse_lazy('organization_preview')}),
        }


class OrganizationAdmin(VersionAdmin):
    readonly_fields = ('creation_date', 'current_plan', 'temporary_extension_available', 'temporary_paid_until')
    fields = ('name', 'slug', 'short_name', 'current_plan', 'paid_until', 'is_open', 'is_unlisted', 'about', 'logo_override_image', 'slots',
              'creation_date', 'admins', 'temporary_extension_available', 'temporary_paid_until')
    list_display = ('name', 'short_name', 'current_plan', 'paid_until', 'is_open', 'is_unlisted', 'slots', 'show_public')
    prepopulated_fields = {'slug': ('name',)}
    actions = ('recalculate_points',)
    actions_on_top = True
    actions_on_bottom = True
    form = OrganizationForm

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        error = getattr(request, '_organization_slug_error', None)
        if error is None:
            return form

        class InvalidSlugForm(form):
            def clean_slug(self):
                raise error

        return InvalidSlugForm

    def change_view(self, request, object_id, form_url='', extra_context=None):
        if request.method != 'POST':
            return super().change_view(request, object_id, form_url, extra_context)
        try:
            with organization_slug_edit() as edit:
                request._organization_slug_edit = edit
                return super().change_view(request, object_id, form_url, extra_context)
        except OrganizationSlugError as exc:
            request._organization_slug_error = exc
        except IntegrityError:
            candidate = getattr(request, '_organization_slug_candidate', None)
            if candidate is None or not organization_slug_taken(candidate):
                raise
            request._organization_slug_error = OrganizationSlugError(_('This organization slug is already in use.'))
        return super().change_view(request, object_id, form_url, extra_context)

    def save_model(self, request, obj, form, change):
        if 'paid_until' in form.changed_data:
            obj.temporary_extension_available = True
            obj.temporary_paid_until = None
        if hasattr(request, '_organization_revision_slug_changed_at'):
            obj.slug_changed_at = request._organization_revision_slug_changed_at
        edit = getattr(request, '_organization_slug_edit', None)
        if not change or getattr(request, '_organization_revision', False) or (
            edit is None and 'slug' not in form.changed_data
        ):
            return super().save_model(request, obj, form, change)

        request._organization_slug_candidate = obj
        with (nullcontext(edit) if edit is not None else organization_slug_edit()) as edit:
            edit.apply(obj, form.initial['slug'], request.user, apply_cooldown=False)
            return super().save_model(request, obj, form, change)

    def _reversion_revisionform_view(self, request, version, template_name, extra_context=None):
        if version.content_type.model_class() is not self.model:
            raise Http404
        request._organization_revision = True
        with transaction.atomic(using=version.db):
            if request.method == 'POST':
                org = Organization.objects.using(version.db).select_for_update().filter(pk=version.object_id).first()
                if org is not None and not self.has_change_permission(request, org):
                    raise PermissionDenied
                if org is not None and version.field_dict.get('slug') != org.slug:
                    self.message_user(request, _('This revision predates a slug change. Edit the current organization instead.'),
                                      level=messages.ERROR)
                    return redirect('admin:judge_organization_history', org.pk)
                if org is not None:
                    request._organization_revision_slug_changed_at = org.slug_changed_at
            return super()._reversion_revisionform_view(request, version, template_name, extra_context)

    @admin.display(description=_('organization plan'))
    def current_plan(self, obj):
        return obj.get_plan_display()

    def show_public(self, obj):
        return format_html('<a href="{0}" style="white-space:nowrap;">{1}</a>',
                           obj.get_absolute_url(), gettext('View on site'))

    show_public.short_description = ''

    def get_readonly_fields(self, request, obj=None):
        fields = self.readonly_fields
        if getattr(request, '_organization_revision', False):
            fields += ('slug',)
        if not request.user.is_superuser:
            fields += ('paid_until', 'slots')
        if not request.user.has_perm('judge.organization_admin'):
            return fields + ('admins', 'is_open')
        return fields

    def get_prepopulated_fields(self, request, obj=None):
        if getattr(request, '_organization_revision', False):
            return {}
        return super().get_prepopulated_fields(request, obj)

    def get_queryset(self, request):
        queryset = Organization.objects.all()
        if request.user.has_perm('judge.edit_all_organization'):
            return queryset
        else:
            return queryset.filter(admins=request.profile.id)

    def has_change_permission(self, request, obj=None):
        if not request.user.has_perm('judge.change_organization'):
            return False
        if request.user.has_perm('judge.edit_all_organization') or obj is None:
            return True
        return obj.is_admin(request.profile)

    def recalculate_points(self, request, queryset):
        count = 0
        for org in queryset:
            org.calculate_points()
            count += 1
        self.message_user(request, ngettext('%d organization has scores recalculated.',
                                            '%d organizations have scores recalculated.',
                                            count) % count)
    recalculate_points.short_description = _('Recalculate scores')


class OrganizationRequestAdmin(admin.ModelAdmin):
    list_display = ('username', 'organization', 'state', 'time')
    readonly_fields = ('user', 'organization')

    def username(self, obj):
        return obj.user.user.username
    username.short_description = _('username')
    username.admin_order_field = 'user__user__username'
