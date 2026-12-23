from operator import attrgetter

from django import forms
from django.contrib import admin, messages
from django.db import transaction
from django.forms import ModelForm
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.html import format_html
from django.utils.translation import gettext, gettext_lazy as _, ngettext
from reversion.admin import VersionAdmin

from judge.models import ExamTagProblemPoint, LanguageLimit, Problem, ProblemClarification, ProblemTranslation, \
    Profile, Solution
from judge.utils.contest_results import refresh_problem_contests, validate_publication
from judge.utils.views import NoBatchDeleteMixin
from judge.utils.problem_mirror import get_mirrorable_source_queryset, validate_mirror_source_for_target
from judge.widgets import AdminHeavySelect2MultipleWidget, AdminHeavySelect2Widget, AdminMartorWidget, \
    AdminSelect2MultipleWidget, AdminSelect2Widget, CheckboxSelectMultipleWithSelectAll


class ProblemForm(ModelForm):
    change_message = forms.CharField(max_length=256, label='Edit reason', required=False)

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop('user', None)
        super(ProblemForm, self).__init__(*args, **kwargs)
        if 'mirror_of' in self.fields:
            choices = get_mirrorable_source_queryset(self.user, target_problem=self.instance).distinct()
            if self.instance.mirror_of_id:
                choices = choices | Problem.objects.filter(
                    pk=self.instance.mirror_of_id, mirror_of__isnull=True, subtask_score_state='OFF',
                ).exclude(external_problem__is_active=True).distinct()
            self.fields['mirror_of'].queryset = choices.distinct()
            widget = self.fields['mirror_of'].widget
            # Admin wraps the actual Select2 widget for related-object buttons.
            widget = getattr(widget, 'widget', widget)
            widget.data_view = None
            widget.data_url = str(reverse_lazy('mirror_problem_select2')) + (
                '?target=%s' % self.instance.pk if self.instance.pk else '')
        self.fields['authors'].widget.can_add_related = False
        self.fields['curators'].widget.can_add_related = False
        self.fields['suggester'].widget.can_add_related = False
        self.fields['testers'].widget.can_add_related = False
        self.fields['banned_users'].widget.can_add_related = False
        if 'banned_judges' in self.fields:
            self.fields['banned_judges'].widget.can_add_related = False
        self.fields['change_message'].widget.attrs.update({
            'placeholder': gettext('Describe the changes you made (optional)'),
        })

    def clean_mirror_of(self):
        source = self.cleaned_data.get('mirror_of')
        validate_mirror_source_for_target(self.user, source, target_problem=self.instance)
        return source

    def clean(self):
        data = super().clean()
        if data.get('mirror_of'):
            # Do not reapply the old selection after converting a root to a mirror.
            data.pop('banned_judges', None)
        return data

    class Meta:
        widgets = {
            'authors': AdminHeavySelect2MultipleWidget(data_view='profile_select2', attrs={'style': 'width: 100%'}),
            'curators': AdminHeavySelect2MultipleWidget(data_view='profile_select2', attrs={'style': 'width: 100%'}),
            'suggester': AdminHeavySelect2Widget(data_view='profile_select2', attrs={'style': 'width: 100%'}),
            'testers': AdminHeavySelect2MultipleWidget(data_view='profile_select2', attrs={'style': 'width: 100%'}),
            'banned_users': AdminHeavySelect2MultipleWidget(data_view='profile_select2',
                                                            attrs={'style': 'width: 100%'}),
            'banned_judges': AdminSelect2MultipleWidget(attrs={'style': 'width: 100%'}),
            'organizations': AdminHeavySelect2MultipleWidget(data_view='organization_select2',
                                                             attrs={'style': 'width: 100%'}),
            'mirror_of': AdminHeavySelect2Widget(data_view='problem_select2', attrs={'style': 'width: 100%'}),
            'exam_tags': AdminHeavySelect2MultipleWidget(data_view='examtag_select2', attrs={'style': 'width: 100%'}),
            'types': AdminSelect2MultipleWidget,
            'group': AdminSelect2Widget,
            'description': AdminMartorWidget(attrs={'data-markdownfy-url': reverse_lazy('problem_preview')}),
        }


class ProblemCreatorListFilter(admin.SimpleListFilter):
    title = parameter_name = 'creator'

    def lookups(self, request, model_admin):
        queryset = Profile.objects.exclude(authored_problems=None).values_list('user__username', flat=True)
        return [(name, name) for name in queryset]

    def queryset(self, request, queryset):
        if self.value() is None:
            return queryset
        return queryset.filter(authors__user__username=self.value())


class LanguageLimitInlineForm(ModelForm):
    class Meta:
        widgets = {'language': AdminSelect2Widget}


class LanguageLimitInline(admin.TabularInline):
    model = LanguageLimit
    fields = ('language', 'time_limit', 'memory_limit')
    form = LanguageLimitInlineForm

    def has_change_permission(self, request, obj=None):
        return not (obj and obj.subtask_tests_locked) and super().has_change_permission(request, obj)

    def has_add_permission(self, request, obj=None):
        return not (obj and obj.subtask_tests_locked) and super().has_add_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return not (obj and obj.subtask_tests_locked) and super().has_delete_permission(request, obj)


class ProblemClarificationForm(ModelForm):
    class Meta:
        widgets = {'description': AdminMartorWidget(attrs={'data-markdownfy-url': reverse_lazy('comment_preview')})}


class ProblemClarificationInline(admin.StackedInline):
    model = ProblemClarification
    fields = ('description',)
    form = ProblemClarificationForm
    extra = 0


class ProblemSolutionForm(ModelForm):
    def __init__(self, *args, **kwargs):
        super(ProblemSolutionForm, self).__init__(*args, **kwargs)
        self.fields['authors'].widget.can_add_related = False

    class Meta:
        widgets = {
            'authors': AdminHeavySelect2MultipleWidget(data_view='profile_select2', attrs={'style': 'width: 100%'}),
            'content': AdminMartorWidget(attrs={'data-markdownfy-url': reverse_lazy('solution_preview')}),
        }


class ProblemSolutionInline(admin.StackedInline):
    model = Solution
    fields = ('is_public', 'publish_on', 'authors', 'content')
    form = ProblemSolutionForm
    extra = 0


class ProblemTranslationForm(ModelForm):
    class Meta:
        widgets = {'description': AdminMartorWidget(attrs={'data-markdownfy-url': reverse_lazy('problem_preview')})}


class ProblemTranslationInline(admin.StackedInline):
    model = ProblemTranslation
    fields = ('language', 'name', 'description')
    form = ProblemTranslationForm
    extra = 0

    def has_permission_full_markup(self, request, obj=None):
        if not obj:
            return True
        return request.user.has_perm('judge.problem_full_markup') or not obj.is_full_markup

    has_add_permission = has_change_permission = has_delete_permission = has_permission_full_markup


class ProblemAdmin(NoBatchDeleteMixin, VersionAdmin):
    def get_form(self, request, obj=None, **kwargs):
        base_form = super().get_form(request, obj, **kwargs)
        base_form.base_fields['authors'].queryset = Profile.objects.all()

        class UserProblemForm(base_form):
            def __init__(self, *args, **form_kwargs):
                form_kwargs['user'] = request.user
                super().__init__(*args, **form_kwargs)

        return UserProblemForm

    fieldsets = (
        (None, {
            'fields': (
                'code', 'name', 'suggester', 'is_public', 'is_manually_managed', 'date', 'authors',
                'curators', 'testers', 'is_organization_private', 'organizations', 'submission_source_visibility_mode',
                'testcase_visibility_mode', 'testcase_result_visibility_mode', 'allow_view_feedback',
                'is_full_markup', 'pdf_url', 'source', 'mirror_of', 'mirror_root', 'description', 'license',
            ),
        }),
        (_('Social Media'), {'classes': ('collapse',), 'fields': ('og_image', 'summary')}),
        (_('Taxonomy'), {'fields': ('types', 'group', 'exam_tags')}),
        (_('Points'), {'fields': (('points', 'partial'), 'short_circuit', 'is_official_test')}),
        (_('Limits'), {'fields': ('time_limit', 'memory_limit')}),
        (_('Language'), {'fields': ('allowed_languages',)}),
        (_('Justice'), {'fields': ('banned_users',)}),
        (_('History'), {'fields': ('change_message',)}),
    )
    list_display = ['code', 'name', 'date', 'show_authors', 'points', 'is_public', 'show_public']
    ordering = ['-date']
    search_fields = ('code', 'name', 'authors__user__username', 'curators__user__username')
    inlines = [LanguageLimitInline, ProblemClarificationInline, ProblemSolutionInline, ProblemTranslationInline]
    list_max_show_all = 1000
    actions_on_top = True
    actions_on_bottom = True
    list_filter = ('is_public', ProblemCreatorListFilter)
    form = ProblemForm
    # `date` is "date of publishing" and legitimately NULL for unpublished
    # problems; date_hierarchy crashes Django's admin_list on the None row
    # (None.year), taking the whole changelist down. Unpublished problems are
    # reachable via the is_public filter instead.

    @staticmethod
    def _remove_field_from_fieldsets(fields, field_name):
        filtered_fields = []
        for field in fields:
            if field == field_name:
                continue
            if isinstance(field, (tuple, list)):
                field = tuple(item for item in field if item != field_name)
                if not field:
                    continue
            filtered_fields.append(field)
        return tuple(filtered_fields)

    def get_fieldsets(self, request, obj=None):
        fieldsets = super(ProblemAdmin, self).get_fieldsets(request, obj)
        if request.user.is_superuser:
            field = 'inherited_banned_judges' if obj and obj.is_mirror else 'banned_judges'
            return tuple(
                (name, {**options, 'fields': (*options['fields'], field)})
                if 'banned_users' in options['fields'] else (name, options)
                for name, options in fieldsets
            )

        return tuple(
            (
                name,
                {
                    **options,
                    'fields': self._remove_field_from_fieldsets(options.get('fields', ()), 'is_official_test'),
                },
            )
            for name, options in fieldsets
        )

    def get_actions(self, request):
        actions = super(ProblemAdmin, self).get_actions(request)

        if request.user.has_perm('judge.change_public_visibility'):
            func, name, desc = self.get_action('make_public_and_update_publish_date')
            actions[name] = (func, name, desc)

            func, name, desc = self.get_action('make_private')
            actions[name] = (func, name, desc)

        return actions

    def get_readonly_fields(self, request, obj=None):
        fields = self.readonly_fields
        if obj and obj.is_mirror:
            fields += ('inherited_banned_judges',)
        if obj and obj.subtask_tests_locked:
            fields += ('code', 'points', 'partial', 'time_limit', 'memory_limit',
                       'is_organization_private', 'is_manually_managed', 'mirror_of')
        if not request.user.has_perm('judge.change_public_visibility'):
            fields += ('is_public',)
        if not request.user.has_perm('judge.change_manually_managed'):
            fields += ('is_manually_managed',)
        if not request.user.is_superuser:
            fields += ('exam_tags',)
        if not request.user.has_perm('judge.problem_full_markup'):
            fields += ('is_full_markup',)
            if obj and obj.is_full_markup:
                fields += ('description',)
        fields += ('mirror_root',)
        return fields

    @admin.display(description=_('Banned judges'))
    def inherited_banned_judges(self, obj):
        names = ', '.join(obj.banned_judges_for().values_list('name', flat=True)) or gettext('None')
        link = format_html('<a href="{}">{}</a>', reverse('admin:judge_problem_change', args=[obj.mirror_of_id]),
                           obj.mirror_of.code)
        return format_html(gettext('{judges} (inherited from {root})'), judges=names, root=link)

    def show_authors(self, obj):
        return ', '.join(map(attrgetter('user.username'), obj.authors.all()))

    show_authors.short_description = _('Authors')

    def show_public(self, obj):
        return format_html('<a href="{1}">{0}</a>', gettext('View on site'), obj.get_absolute_url())

    show_public.short_description = ''

    def _rescore(self, request, problem_id, publicy_changed=False):
        from judge.tasks import rescore_problem
        transaction.on_commit(rescore_problem.s(problem_id, publicy_changed).delay)

    def _refresh_visibility(self, changed):
        from judge.signals import queue_exams_snapshot_rebuild

        # Both actions use QuerySet.update(), bypassing Problem.post_save.
        if ExamTagProblemPoint.objects.filter(problem_id__in=changed, exam_tag__is_public=True,
                                              problem__is_organization_private=False).exists():
            queue_exams_snapshot_rebuild()
        transaction.on_commit(lambda: refresh_problem_contests(changed))

    @transaction.atomic
    def make_public_and_update_publish_date(self, request, queryset):
        selected = dict(queryset.select_for_update().order_by('pk').values_list('pk', 'is_public'))
        changed = [pk for pk, public in selected.items() if not public]
        try:
            validate_publication(changed)
        except forms.ValidationError as exc:
            self.message_user(request, exc.messages[0], messages.ERROR)
            return
        count = Problem.objects.filter(pk__in=selected).update(is_public=True, date=timezone.now())
        self._refresh_visibility(changed)
        for problem_id in selected:
            self._rescore(request, problem_id, True)

        self.message_user(request, ngettext('%d problem successfully marked as public.',
                                            '%d problems successfully marked as public.',
                                            count) % count)

    make_public_and_update_publish_date.short_description = _('Mark problems as public and set publish date to now')

    @transaction.atomic
    def make_private(self, request, queryset):
        selected = dict(queryset.select_for_update().order_by('pk').values_list('pk', 'is_public'))
        changed = [pk for pk, public in selected.items() if public]
        count = Problem.objects.filter(pk__in=selected).update(is_public=False)
        self._refresh_visibility(changed)
        for problem_id in selected:
            self._rescore(request, problem_id, True)
        self.message_user(request, ngettext('%d problem successfully marked as private.',
                                            '%d problems successfully marked as private.',
                                            count) % count)

    make_private.short_description = _('Mark problems as private')

    def get_queryset(self, request):
        return Problem.get_editable_problems(request.user).prefetch_related('authors__user').distinct()

    def render_change_form(self, request, context, add=False, change=False, form_url='', obj=None):
        if request.user.is_superuser and obj and obj.pk:
            context['subtask_score_problem'] = Problem.objects.get(pk=obj.pk)
        return super().render_change_form(request, context, add=add, change=change, form_url=form_url, obj=obj)

    def has_change_permission(self, request, obj=None):
        if obj is None:
            return request.user.has_perm('judge.edit_own_problem')
        return obj.is_editable_by(request.user)

    def formfield_for_manytomany(self, db_field, request=None, **kwargs):
        if db_field.name == 'allowed_languages':
            kwargs['widget'] = CheckboxSelectMultipleWithSelectAll()
        return super(ProblemAdmin, self).formfield_for_manytomany(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        # Manually managed datasets have no test upload and Apply form.
        if not change and obj.is_manually_managed:
            obj.is_locked = True
        super(ProblemAdmin, self).save_model(request, obj, form, change)
        if (
            form.changed_data and
            any(f in form.changed_data for f in ('is_public', 'is_organization_private', 'partial'))
        ):
            self._rescore(request, obj.id, 'is_public' in form.changed_data)

    def construct_change_message(self, request, form, *args, **kwargs):
        if form.cleaned_data.get('change_message'):
            return form.cleaned_data['change_message']
        return super(ProblemAdmin, self).construct_change_message(request, form, *args, **kwargs)
