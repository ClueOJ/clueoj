import json
import mimetypes
import os
import uuid
from contextlib import ExitStack
from itertools import chain
from zipfile import BadZipfile, ZipFile

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.forms import BaseModelFormSet, BooleanField, CharField, ChoiceField, Form, HiddenInput, ModelChoiceField, \
    ModelForm, NumberInput, RadioSelect, Select, Textarea, formset_factory
from django.http import Http404, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape, format_html
from django.utils.safestring import mark_safe
from django.utils.translation import gettext as _, gettext_lazy
from django.views.generic import DetailView

from judge.forms import FREE_ORGANIZATION_PLAN_MESSAGE
from judge.highlight_code import highlight_code
from judge.models import Language, Problem, ProblemData, ProblemTestCase, ProblemTestDataUsage, Submission, \
    problem_data_storage
from judge.models.problem_data import CUSTOM_CHECKERS, IO_METHODS
from judge.utils.problem_data import (ProblemDataCompiler, ProblemDataError, clear_inactive_problem_data,
                                      has_applied_empty_tests, problem_data_lock, rollback_problem_data_files)
from judge.utils.test_data_lock import locked_problem, require_editing, unlock_tests
from judge.utils import test_data_lock
from judge.utils.batch_scoring import editable_batch_policies, save_batch_policies
from judge.utils.conservative import dependency_context, save_dependencies
from judge.utils.problem_mirror import get_mirrorable_source_queryset, test_data_source, validate_mirror_source_for_target
from judge.utils.problem_test_data_usage import save_test_data_usage
from judge.utils.unicode import utf8text
from judge.utils.views import TitleMixin, add_file_response, generic_message
from judge.views.problem import ProblemMixin
from judge.widgets import HeavySelect2Widget, Select2Widget

mimetypes.init()
mimetypes.add_type('application/x-yaml', '.yml')

try:
    from judge.models import ExternalJudgeConfig, ExternalProblem
    from judge.utils.external_judge_client import ExternalJudgeClient, ExternalJudgeError, user_safe_message
except (ImportError, AttributeError):
    ExternalJudgeConfig = None
    ExternalProblem = None
    ExternalJudgeClient = None
    ExternalJudgeError = Exception

    def user_safe_message(exc):
        return str(exc)


def _can_download_problem_data(user, problem):
    if not user.is_authenticated:
        return False
    source = test_data_source(problem)
    data = getattr(source, 'data_files', None)
    if data and data.archive_source_problem_id not in (None, source.pk):
        return False
    return (user.is_superuser or source.is_editable_by(user) or
            source.can_download_data_as_free_organization_admin(user))


def _problem_external_problem(problem):
    if problem is None or ExternalProblem is None:
        return None
    try:
        return problem.external_problem
    except ExternalProblem.DoesNotExist:
        return None


def _problem_has_external_problem(problem):
    external_problem = _problem_external_problem(problem)
    return bool(external_problem and external_problem.is_active)


def _problem_is_external(problem):
    external_problem = _problem_external_problem(problem)
    return bool(external_problem and external_problem.is_available)


def checker_args_cleaner(self):
    data = self.cleaned_data['checker_args']
    if not data or data.isspace():
        return ''
    try:
        args = json.loads(data)
        if not isinstance(args, dict):
            raise ValidationError(_('Checker arguments must be a JSON object.'))
    except ValueError:
        raise ValidationError(_('Checker arguments is invalid JSON.'))
    if ('treat_checker_points_as_percentage' in args and
            not isinstance(args['treat_checker_points_as_percentage'], bool)):
        raise ValidationError(_('treat_checker_points_as_percentage must be true or false.'))
    return data


def grader_args_cleaner(self):
    data = self.cleaned_data['grader_args']
    if not data or data.isspace():
        return ''
    try:
        args = json.loads(data)
        if not isinstance(args, dict):
            raise ValidationError(_('Grader arguments must be a JSON object'))
    except ValueError:
        raise ValidationError(_('Grader arguments is invalid JSON'))
    if ('treat_checker_points_as_percentage' in args and
            not isinstance(args['treat_checker_points_as_percentage'], bool)):
        raise ValidationError(_('treat_checker_points_as_percentage must be true or false.'))
    return data


class ProblemDataForm(ModelForm):
    io_method = ChoiceField(choices=IO_METHODS, label=gettext_lazy('IO Method'), initial='standard', required=False,
                            widget=Select2Widget(attrs={'style': 'width: 200px'}))
    io_input_file = CharField(max_length=100, label=gettext_lazy('Input from file'), required=False)
    io_output_file = CharField(max_length=100, label=gettext_lazy('Output to file'), required=False)
    checker_type = ChoiceField(choices=CUSTOM_CHECKERS, widget=Select2Widget(attrs={'style': 'width: 200px'}))

    def clean_zipfile(self):
        if hasattr(self, 'zip_valid') and not self.zip_valid:
            raise ValidationError(_('Your zip file is invalid!'))
        return self.cleaned_data['zipfile']

    clean_checker_args = checker_args_cleaner
    clean_grader_args = grader_args_cleaner

    class Meta:
        model = ProblemData
        fields = [
            'zipfile',
            'grader', 'io_method', 'io_input_file', 'io_output_file',
            'custom_grader', 'custom_header', 'grader_args',
            'checker', 'custom_checker', 'checker_args', 'checker_type',
            'output_limit',
        ]
        widgets = {
            'checker_args': HiddenInput,
            'checker': Select2Widget(attrs={'style': 'width: 200px'}),
            'grader': Select2Widget(attrs={'style': 'width: 200px'}),
        }
        help_texts = {
            'output_limit': _('Can be left blank. In case the output can be too long (over 20MB), please set this.'),
        }


class ProblemCaseForm(ModelForm):
    clean_checker_args = checker_args_cleaner

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Accept older clients that have not rendered the new selector yet.
        self.fields['batch_type'].required = False

    def clean_batch_type(self):
        return self.cleaned_data.get('batch_type') or self.instance.batch_type or 'sum'

    class Meta:
        model = ProblemTestCase
        fields = ('order', 'type', 'input_file', 'output_file', 'points', 'batch_type',
                  'is_pretest',  # 'output_limit', 'output_prefix',
                  'checker', 'checker_args', 'generator_args')
        widgets = {
            'generator_args': HiddenInput,
            'type': Select(attrs={'style': 'width: 100%'}),
            'points': NumberInput(attrs={'style': 'width: 4em'}),
            # 'output_prefix': NumberInput(attrs={'style': 'width: 4.5em'}),
            # 'output_limit': NumberInput(attrs={'style': 'width: 6em'}),
            'checker_args': HiddenInput,
        }


class ProblemCaseFormSet(formset_factory(ProblemCaseForm, formset=BaseModelFormSet, extra=0, max_num=1,
                                         can_delete=True)):
    model = ProblemTestCase

    def __init__(self, *args, **kwargs):
        self.valid_files = kwargs.pop('valid_files', None)
        super(ProblemCaseFormSet, self).__init__(*args, **kwargs)

    def _construct_form(self, i, **kwargs):
        form = super(ProblemCaseFormSet, self)._construct_form(i, **kwargs)
        form.valid_files = self.valid_files
        return form

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        active = None
        weights = []

        def finish_batch():
            if active and weights and not sum(weights):
                active.add_error('points', _('A batch needs at least one positive test weight.'))

        forms = sorted(self.forms, key=lambda form: form.cleaned_data.get('order') or 0)
        for form in forms:
            values = form.cleaned_data
            if not values or values.get('DELETE'):
                continue
            kind = values.get('type')
            if kind in ('S', 'E'):
                finish_batch()
                active = form if kind == 'S' else None
                weights = []
            elif kind == 'C' and active:
                weight = values.get('points')
                if active.cleaned_data['batch_type'] == 'sum':
                    weight = 1 if weight is None else weight
                    if weight < 0:
                        form.add_error('points', _('Test weights must be non-negative integers.'))
                    else:
                        form.cleaned_data['points'] = form.instance.points = weight
                        weights.append(weight)
                else:
                    weight = 1 if weight is None else weight
                    if weight != (1 if form.initial.get('points') is None else form.initial['points']):
                        form.add_error('points', _('Test weights can only be edited in Sum batches.'))
                    weights.append(weight)
        finish_batch()


if ExternalProblem is not None:
    class ExternalJudgeForm(ModelForm):
        enabled = BooleanField(required=False, label=gettext_lazy('Enable Virtual Judge'))
        config = ModelChoiceField(
            queryset=ExternalJudgeConfig.objects.filter(is_active=True),
            required=False,
            label=gettext_lazy('VJudge server'),
            widget=Select2Widget(attrs={'style': 'width: 260px'}),
        )
        language_mappings = CharField(
            required=False,
            label=gettext_lazy('Language mappings'),
            widget=Textarea(attrs={'rows': 4, 'style': 'display: none;'}),
        )
        metadata_cache = CharField(required=False, widget=HiddenInput)

        class Meta:
            model = ExternalProblem
            fields = ('config', 'oj', 'external_problem_id', 'language_mappings', 'metadata_cache')

        def __init__(self, *args, **kwargs):
            self.problem = kwargs.pop('problem')
            self.enabled_override = kwargs.pop('enabled_override', None)
            super(ExternalJudgeForm, self).__init__(*args, **kwargs)
            self.fields['oj'].required = False
            self.fields['external_problem_id'].required = False
            if self.instance.pk:
                self.initial['enabled'] = self.instance.is_active
                self.initial['language_mappings'] = json.dumps(
                    self.instance.language_mappings or [], ensure_ascii=False,
                )
                self.initial['metadata_cache'] = json.dumps(self.instance.metadata_cache or {}, ensure_ascii=False)

        def clean(self):
            cleaned_data = super(ExternalJudgeForm, self).clean()
            enabled = (
                self.enabled_override
                if self.enabled_override is not None
                else cleaned_data.get('enabled')
            )
            cleaned_data['enabled'] = enabled
            if enabled:
                for field in ('config', 'oj', 'external_problem_id'):
                    if not cleaned_data.get(field):
                        self.add_error(field, _('This field is required when Virtual Judge is enabled.'))

            raw_mappings = cleaned_data.get('language_mappings') or '[]'
            try:
                mappings = json.loads(raw_mappings)
            except ValueError:
                raise ValidationError(_('Language mappings must be valid JSON.'))
            if not isinstance(mappings, list):
                raise ValidationError(_('Language mappings must be a JSON list.'))

            language_keys = {
                key.lower(): key for key in Language.objects.order_by('key').values_list('key', flat=True)
            }
            normalized = []
            invalid_site_keys = []
            for mapping in mappings:
                if not isinstance(mapping, dict):
                    continue
                clueoj_key = (mapping.get('clueoj_key') or '').strip()
                vjudge_id = str(mapping.get('vjudge_id') or '').strip()
                vjudge_name = (mapping.get('vjudge_name') or '').strip()
                if clueoj_key and vjudge_id:
                    canonical_clueoj_key = language_keys.get(clueoj_key.lower())
                    if enabled and canonical_clueoj_key is None:
                        invalid_site_keys.append(clueoj_key)
                        continue
                    normalized.append({
                        'clueoj_key': canonical_clueoj_key or clueoj_key,
                        'vjudge_id': vjudge_id,
                        'vjudge_name': vjudge_name,
                    })
            if invalid_site_keys:
                self.add_error(
                    'language_mappings',
                    _('Unknown ClueOJ language key(s): %(keys)s. Use an existing language key.') % {
                        'keys': ', '.join(sorted(set(invalid_site_keys))),
                    },
                )
            if enabled and not normalized and not invalid_site_keys:
                raise ValidationError(_('At least one language mapping is required when Virtual Judge is enabled.'))
            cleaned_data['language_mappings'] = normalized
            raw_metadata = cleaned_data.get('metadata_cache') or '{}'
            try:
                metadata = json.loads(raw_metadata)
            except ValueError:
                metadata = {}
            cleaned_data['metadata_cache'] = metadata if isinstance(metadata, dict) else {}
            return cleaned_data

        def save(self, commit=True):
            if self.instance.pk:
                instance = super(ExternalJudgeForm, self).save(commit=False)
            else:
                instance = ExternalProblem(problem=self.problem)
            instance.config = self.cleaned_data.get('config')
            instance.oj = self.cleaned_data.get('oj') or instance.oj or ''
            instance.external_problem_id = (
                self.cleaned_data.get('external_problem_id') or instance.external_problem_id or ''
            )
            instance.metadata_cache = self.cleaned_data.get('metadata_cache') or instance.metadata_cache or {}
            if instance.metadata_cache:
                instance.last_synced_at = timezone.now()
            instance.language_mappings = self.cleaned_data.get('language_mappings') or []
            instance.is_active = self.cleaned_data.get('enabled')
            if commit:
                instance.save()
            return instance
else:
    class ExternalJudgeForm(Form):
        enabled = BooleanField(required=False, label=gettext_lazy('Enable Virtual Judge'))
        config = ChoiceField(choices=(), required=False, label=gettext_lazy('VJudge server'))
        oj = CharField(required=False, label=gettext_lazy('OJ identifier'))
        external_problem_id = CharField(required=False, label=gettext_lazy('external problem ID'))
        language_mappings = CharField(required=False, widget=Textarea(attrs={'style': 'display: none;'}))
        metadata_cache = CharField(required=False, widget=HiddenInput)

        def __init__(self, *args, **kwargs):
            kwargs.pop('problem', None)
            kwargs.pop('enabled_override', None)
            kwargs.pop('instance', None)
            super(ExternalJudgeForm, self).__init__(*args, **kwargs)

        def clean(self):
            cleaned_data = super(ExternalJudgeForm, self).clean()
            if cleaned_data.get('enabled'):
                raise ValidationError(_('Virtual Judge is not configured on this site.'))
            return cleaned_data


class ProblemMirrorForm(ModelForm):
    TEST_SOURCE_LOCAL = 'local'
    TEST_SOURCE_MIRROR = 'mirror'
    TEST_SOURCE_EXTERNAL = 'external'
    TEST_SOURCE_CHOICES = (
        (TEST_SOURCE_LOCAL, gettext_lazy('Uploaded test data')),
        (TEST_SOURCE_MIRROR, gettext_lazy('Mirror another problem')),
        (TEST_SOURCE_EXTERNAL, gettext_lazy('Virtual Judge')),
    )

    test_source = ChoiceField(
        choices=TEST_SOURCE_CHOICES,
        label=gettext_lazy('Test source'),
        widget=RadioSelect,
    )
    required_css_class = 'required'

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop('user', None)
        super(ProblemMirrorForm, self).__init__(*args, **kwargs)

        target_problem = self.instance if (self.instance and self.instance.pk) else None

        source = self.fields['mirror_of']
        source.required = False
        source.empty_label = gettext_lazy('None')
        source.label_from_instance = lambda obj: '%s - %s' % (obj.code, obj.name)
        if target_problem is not None:
            source.widget.data_url = '%s?target=%s' % (reverse('mirror_problem_select2'), target_problem.pk)

        if not self.is_bound:
            if _problem_has_external_problem(target_problem):
                self.initial['test_source'] = self.TEST_SOURCE_EXTERNAL
            elif target_problem and target_problem.is_mirror:
                self.initial['test_source'] = self.TEST_SOURCE_MIRROR
            else:
                self.initial['test_source'] = self.TEST_SOURCE_LOCAL

        source.queryset = get_mirrorable_source_queryset(
            self.user, target_problem=target_problem,
        )
        if target_problem is not None and target_problem.mirror_of_id is not None:
            source.queryset = (
                source.queryset | Problem.objects.filter(
                    pk=target_problem.mirror_of_id, mirror_of__isnull=True, subtask_score_state='OFF',
                ).exclude(external_problem__is_active=True).distinct()
            ).distinct()

    def clean_mirror_of(self):
        if self.data.get(self.add_prefix('test_source')) != self.TEST_SOURCE_MIRROR:
            return None
        mirror_of = self.cleaned_data.get('mirror_of')
        target_problem = self.instance if (self.instance and self.instance.pk) else None
        validate_mirror_source_for_target(
            user=self.user,
            source=mirror_of,
            target_problem=target_problem,
        )
        return mirror_of

    def clean(self):
        cleaned_data = super(ProblemMirrorForm, self).clean()
        test_source = cleaned_data.get('test_source')
        mirror_of = cleaned_data.get('mirror_of')
        if test_source == self.TEST_SOURCE_MIRROR:
            if mirror_of is None:
                self.add_error('mirror_of', _('Select a source problem for Mirror test data.'))
        else:
            cleaned_data['mirror_of'] = None
        return cleaned_data

    class Meta:
        model = Problem
        fields = ('test_source', 'mirror_of')
        widgets = {
            'mirror_of': HeavySelect2Widget(data_view='mirror_problem_select2', attrs={
                'style': 'width: 100%',
                'data-allow-clear': 'true',
                'data-ajax--delay': 250,
            }),
        }
        help_texts = {
            'mirror_of': gettext_lazy(
                'Select a root problem whose complete test data will be used.',
            ),
        }


class ProblemManagerMixin(LoginRequiredMixin, ProblemMixin, DetailView):
    free_plan_readonly = False
    allow_manual_scoring = False

    def allow_free_plan_readonly(self, problem):
        return False

    def get_object(self, queryset=None):
        self.free_plan_readonly = False
        problem = super(ProblemManagerMixin, self).get_object(queryset)
        if problem.is_manually_managed and not self.allow_manual_scoring:
            raise Http404()
        if self.request.user.is_superuser:
            return problem

        if problem.is_blocked_by_free_organization_plan(self.request.user):
            if self.allow_free_plan_readonly(problem):
                self.free_plan_readonly = True
                return problem
            raise Http404()

        if problem.is_editable_by(self.request.user):
            return problem
        raise Http404()


class ProblemSubmissionDiff(TitleMixin, ProblemMixin, DetailView):
    template_name = 'problem/submission-diff.html'

    def get_title(self):
        return _('Comparing submissions for {0}').format(self.object.name)

    def get_content_title(self):
        return mark_safe(escape(_('Comparing submissions for {0}')).format(
            format_html('<a href="{1}">{0}</a>', self.object.name, reverse('problem_detail', args=[self.object.code])),
        ))

    def get_object(self, queryset=None):
        problem = super(ProblemSubmissionDiff, self).get_object(queryset)
        if problem.is_editable_by(self.request.user):
            return problem
        raise Http404()

    def get_context_data(self, **kwargs):
        context = super(ProblemSubmissionDiff, self).get_context_data(**kwargs)

        subs = None
        if 'username' in self.request.GET:
            usernames = self.request.GET.getlist('username')
            subs = Submission.visible.filter(problem=self.object, user__user__username__in=usernames)
        elif 'id' in self.request.GET:
            ids = self.request.GET.getlist('id')
            subs = Submission.visible.filter(problem=self.object, id__in=ids)

        if not subs:
            raise Submission.DoesNotExist()

        subs = subs.order_by('id')
        context['submissions'] = subs.filter(language__file_only=False)

        # If we have associated data we can do better than just guess
        data = ProblemTestCase.objects.filter(dataset=self.object, type='C')
        if data:
            num_cases = data.count()
        else:
            num_cases = subs.first().test_cases.count()
        context['num_cases'] = num_cases
        return context

    def get(self, request, *args, **kwargs):
        try:
            return super(ProblemSubmissionDiff, self).get(request, *args, **kwargs)
        except Submission.DoesNotExist:
            return generic_message(self.request, _('No such submissions'), _('Could not find any submissions.'))


class ProblemDataView(TitleMixin, ProblemManagerMixin):
    def get(self, request, *args, **kwargs):
        problem = self.get_object()
        if problem.subtask_tests_locked:
            from judge.utils.invocations import can_invoke
            return render(request, 'problem/data-locked.html', {'problem': problem,
                          'title': _('Test data locked'), 'batches': problem.subtask_score_config.get('full', []),
                          'can_invocations': can_invoke(request.user, problem),
                          **(dependency_context(problem) if request.user.is_superuser else {})})
        return super().get(request, *args, **kwargs)

    template_name = 'problem/data.html'
    allow_manual_scoring = True

    def allow_free_plan_readonly(self, problem):
        return self.request.method in ('GET', 'HEAD') and \
            problem.can_download_data_as_free_organization_admin(self.request.user)

    def get_title(self):
        return _('Editing data for {0}').format(self.object.name)

    def get_content_title(self):
        return mark_safe(escape(_('Editing data for %s')) % (
            format_html('<a href="{1}">{0}</a>', self.object.name,
                        reverse('problem_detail', args=[self.object.code]))))

    def get_data_form(self, post=False, reset=False):
        data = ProblemData.objects.filter(problem=self.object).first() or ProblemData(problem=self.object)
        if reset or self.object.is_mirror or data.archive_source_problem_id not in (None, self.object.pk):
            # Legacy mirror files are inactive. A switch to local starts with a fresh dataset.
            data = ProblemData(pk=data.pk, problem=self.object, legacy_batch_type=data.legacy_batch_type,
                               batch_scoring_overrides=data.batch_scoring_overrides)
        return ProblemDataForm(data=self.request.POST if post else None, prefix='problem-data',
                               files=self.request.FILES if post else None, instance=data)

    def get_case_formset(self, files, post=False, reset=False):
        cases = ProblemTestCase.objects.filter(dataset_id=self.object.pk).order_by('order')
        data = ProblemData.objects.filter(problem=self.object).first()
        if reset or self.object.is_mirror or (data and data.archive_source_problem_id not in (None, self.object.pk)):
            cases = cases.none()
        return ProblemCaseFormSet(data=self.request.POST if post else None, prefix='cases', valid_files=files,
                                  queryset=cases)

    def get_mirror_form(self, post=False):
        return ProblemMirrorForm(
            data=self.request.POST if post else None,
            prefix='mirror',
            instance=self.object,
            user=self.request.user,
        )

    def get_external_form(self, post=False, enabled_override=None):
        instance = None
        if ExternalProblem is not None:
            instance = _problem_external_problem(self.object) or ExternalProblem(problem=self.object)
        return ExternalJudgeForm(
            data=self.request.POST if post else None,
            prefix='external',
            instance=instance,
            problem=self.object,
            enabled_override=enabled_override,
        )

    def get_valid_files(self, data, post=False):
        uploaded = self.request.FILES.get('problem-data-zipfile') if post else None
        try:
            if post and 'problem-data-zipfile-clear' in self.request.POST:
                return []
            if uploaded is not None:
                with ZipFile(uploaded) as archive:
                    return archive.namelist()
            if data.zipfile:
                with ZipFile(data.zipfile.path) as archive:
                    return archive.namelist()
        except (BadZipfile, OSError):
            return False if uploaded is not None else []
        return []

    def _save_cases_formset(self, problem, cases_formset):
        for case in cases_formset.save(commit=False):
            case.dataset_id = problem.id
            case.save()
        for case in cases_formset.deleted_objects:
            case.delete()

    def get_context_data(self, **kwargs):
        context = super(ProblemDataView, self).get_context_data(**kwargs)
        from judge.utils.invocations import can_invoke
        context['can_invocations'] = can_invoke(self.request.user, self.object)
        if 'data_form' not in context:
            data_form = self.get_data_form()
            valid_files = self.get_valid_files(data_form.instance)
            context['data_form'] = data_form
            context['valid_files'] = valid_files
            context['data_form'].zip_valid = valid_files is not False
            context['cases_formset'] = self.get_case_formset(valid_files)
        if 'mirror_form' not in context:
            context['mirror_form'] = self.get_mirror_form()
        if 'external_form' not in context:
            context['external_form'] = self.get_external_form()
        context['valid_files_json'] = mark_safe(json.dumps(context['valid_files']))
        context['valid_files'] = set(context['valid_files'])
        context['all_case_forms'] = chain(context['cases_formset'], [context['cases_formset'].empty_form])

        if self.request.user.has_perm('judge.create_mass_testcases'):
            context['testcase_limit'] = 9999
            context['testcase_soft_limit'] = 9999
        else:
            context['testcase_limit'] = settings.VNOJ_TESTCASE_HARD_LIMIT
            context['testcase_soft_limit'] = settings.VNOJ_TESTCASE_SOFT_LIMIT
        context['test_data_locked'] = self.object.is_locked
        context['is_readonly_free_plan'] = self.free_plan_readonly
        context['free_plan_message'] = FREE_ORGANIZATION_PLAN_MESSAGE
        context['is_mirror_problem'] = self.object.is_mirror
        context['is_external_problem'] = _problem_has_external_problem(self.object)
        context['external_problem'] = _problem_external_problem(self.object)
        mirror_form = context['mirror_form']
        if mirror_form.is_bound:
            context['test_source_mode'] = (
                mirror_form['test_source'].value() or ProblemMirrorForm.TEST_SOURCE_LOCAL
            )
        else:
            context['test_source_mode'] = mirror_form.initial.get(
                'test_source',
                ProblemMirrorForm.TEST_SOURCE_LOCAL,
            )
        context['mirror_source'] = self.object.mirror_of
        context['mirror_root'] = self.object.mirror_root
        context['mirror_dependents_count'] = self.object.direct_mirrors.count()
        target = self._storage_target()
        context['tests_applied_empty'] = not target.is_locked and has_applied_empty_tests(target)
        archived_usage = self._archived_usage()
        context['storage_archived'] = archived_usage is not None
        context['batch_policy_rows'] = (editable_batch_policies(self.object)
                                       if archived_usage is None and not self.object.is_mirror and
                                       self.object.is_manually_managed else [])
        context['storage_restore_in_flight'] = archived_usage is not None and bool(
            cache.get('storage:data-page:restoring:%s' % archived_usage.problem_id)
        )
        if self.request.user.is_superuser:
            context.update(dependency_context(self.object))
        return context

    def _storage_target(self):
        return test_data_source(self.object)

    def _archived_usage(self):
        """Return the usage row when local test data is cleared but a READY R2 snapshot exists."""
        if not getattr(settings, 'STORAGE_PLATFORM_ENABLED', False):
            return None
        from judge.models.storage import StorageProblemUsage
        target = self._storage_target()
        if has_applied_empty_tests(target):
            return None
        usage = StorageProblemUsage.objects.filter(
            problem_id=target.pk, catalog_state='present', local_status='missing',
        ).first()
        if usage is not None and (usage.r2_status or '').upper() == 'READY':
            return usage
        return None

    def _restore_archived_storage(self, request):
        from judge.tasks.storage import storage_sync_after_restore
        from judge.utils import storage_client
        target = self._storage_target()
        if has_applied_empty_tests(target):
            return generic_message(request, _('Test data is empty'),
                                   _('An empty test set has been applied. Add tests and apply them to resume judging.'),
                                   status=409)
        result = storage_client.ensure_problem_ready(str(target.pk))
        if result.get('ready') is True or result.get('state') == storage_client.READY_STATE_RESTORING:
            cache.set('storage:data-page:restoring:%s' % target.pk, 1, 900)
            job_id = result.get('job_id')
            if job_id:
                storage_sync_after_restore.delay(job_id)
        return HttpResponseRedirect(request.get_full_path())

    def check_valid(self, mirror_form, external_form, data_form, cases_formset):
        if not mirror_form.is_valid() or not external_form.is_valid():
            return False
        test_source = mirror_form.cleaned_data.get('test_source')
        if external_form.cleaned_data.get('enabled') != (test_source == ProblemMirrorForm.TEST_SOURCE_EXTERNAL):
            mirror_form.add_error('test_source', _('The selected test source could not be applied.'))
            return False
        if test_source != ProblemMirrorForm.TEST_SOURCE_LOCAL:
            if 'problem-data-zipfile' in self.request.FILES or self.request.POST.get('problem-data-zipfile-clear'):
                mirror_form.add_error(None, _('Mirror or Virtual Judge problems cannot upload archives directly.'))
                return False
            return True
        if not data_form.is_valid():
            return False
        if not cases_formset.is_valid():
            return False
        number_of_cases = cases_formset.total_form_count() - len(cases_formset.deleted_forms)
        if number_of_cases > settings.VNOJ_TESTCASE_HARD_LIMIT and \
           not self.request.user.has_perm('judge.create_mass_testcases'):
            error = ValidationError(
                _('Too many testcases, number of testcases must not exceed %s') % settings.VNOJ_TESTCASE_HARD_LIMIT,
                code='too_many_testcases',
            )
            cases_formset._non_form_errors.append(error)
            return False
        return True

    def post(self, request, *args, **kwargs):
        from judge.utils.subtask_scoring import test_data_edit
        problem = get_object_or_404(Problem, code=kwargs.get(self.slug_url_kwarg))
        if problem.is_blocked_by_free_organization_plan(request.user):
            return generic_message(request, _('Free organization plan'), FREE_ORGANIZATION_PLAN_MESSAGE, status=403)
        self.object = problem = self.get_object()
        action = request.POST.get('action')
        if action == 'save-conservative-dependencies':
            if not request.user.is_superuser:
                return generic_message(request, _('Permission denied'), _('Only superusers can edit Conservative dependencies.'), status=403)
            try:
                save_dependencies(problem, request.POST)
            except ValidationError as exc:
                return generic_message(request, _('Conservative dependencies'), ' '.join(exc.messages), status=400)
            return HttpResponseRedirect(request.path + '#conservative-dependencies')
        if action == 'unlock-tests':
            try:
                unlock_tests(problem.pk)
            except ValidationError as exc:
                return generic_message(request, _('Test data locked'), ' '.join(exc.messages), status=409)
            return HttpResponseRedirect(request.path)
        if action == 'restore-storage':
            return self._restore_archived_storage(request)
        writes_files = request.POST.get('mirror-test_source') == ProblemMirrorForm.TEST_SOURCE_LOCAL
        if ((writes_files or action == 'save-batch-scoring') and not problem.is_mirror and
                self._archived_usage() is not None):
            return generic_message(request, _('Test data not applied'), _(
                'The test data is archived. Restore it from R2 before editing tests or changing batch scoring.'),
                status=409)
        # Retry abort delivery before taking DB/file locks. A failed send cannot open the gate.
        if not problem.is_locked:
            test_data_lock.abort_test_submissions(problem.pk)
        try:
            with ExitStack() as files, locked_problem(problem.pk) as current:
                require_editing(current)
                if writes_files:
                    files.enter_context(problem_data_lock('problem:%s' % problem.pk, timeout=0))
                    files.enter_context(rollback_problem_data_files(current))
                    # Keep rollback available through DB commit, then release the file lock
                    # before storage notifications and other commit callbacks.
                    transaction.on_commit(files.close)
                with test_data_edit([problem.pk]):
                    response = self._post(request, *args, **kwargs)
                    if isinstance(response, HttpResponseRedirect):
                        applied = Problem.objects.get(pk=problem.pk)
                        data = ProblemData.objects.filter(problem=applied).first()
                        scoring_only = getattr(self, '_scoring_only', False)
                        if not scoring_only and not getattr(self, '_data_source_only', False) and data and data.feedback:
                            raise ValidationError(data.feedback)
                        if not (applied.is_manually_managed or applied.is_mirror or applied.has_external_problem):
                            if data and data.tests_applied_empty:
                                # Compile removed init.yml and invalidated the old manifest.
                                # Keep the admission gate closed until there are tests to judge.
                                save_test_data_usage(applied, data)
                                return response
                            if not scoring_only and not (data and data.has_yml()):
                                raise ValidationError(_('Define valid test cases before applying the test data.'))
                        from judge.utils.remote_data import publish_manifest
                        manifest = publish_manifest(applied)
                        if getattr(self, '_data_source_only', False):
                            ProblemTestDataUsage.objects.filter(problem=applied).delete()
                        elif not scoring_only and not save_test_data_usage(applied, data, manifest):
                            ProblemTestDataUsage.objects.filter(problem=applied).delete()
                        Problem.objects.filter(pk=problem.pk).update(is_locked=True)
                    return response
        except (ValidationError, ProblemDataError, BadZipfile, OSError) as exc:
            if isinstance(exc, ValidationError):
                message = ' '.join(exc.messages)
            elif isinstance(exc, ProblemDataError):
                message = exc.message
            elif isinstance(exc, BadZipfile):
                message = _('Your zip file is invalid!')
            else:
                message = _('The tests could not be applied. A judge may still be stopping; try Apply again.')
            return generic_message(request, _('Test data not applied'), message, status=409)

    def _post(self, request, *args, **kwargs):
        problem = get_object_or_404(Problem, code=kwargs.get(self.slug_url_kwarg))
        if problem.is_blocked_by_free_organization_plan(request.user):
            return generic_message(request, _('Free organization plan'), FREE_ORGANIZATION_PLAN_MESSAGE, status=403)

        self.object = problem = self.get_object()
        if request.POST.get('action') == 'restore-storage':
            return self._restore_archived_storage(request)
        if request.POST.get('action') == 'save-batch-scoring':
            self._scoring_only = True
            try:
                save_batch_policies(problem, request.POST)
            except ValidationError as exc:
                return generic_message(request, _('Batch scoring'), ' '.join(exc.messages), status=400)
            return HttpResponseRedirect(request.get_full_path())
        if problem.is_manually_managed:
            return generic_message(request, _('Batch scoring'),
                                   _('Manually managed problems only support scoring edits here.'), status=400)
        # Constructing an unsaved ExternalProblem form instance populates the
        # reverse one-to-one cache. Inspect persisted state before that happens.
        had_external_problem = _problem_has_external_problem(problem)
        was_mirror = problem.is_mirror
        old_data = getattr(problem, 'data_files', None)
        replace_dataset = was_mirror or bool(old_data and old_data.archive_source_problem_id not in (None, problem.pk))
        mirror_form = self.get_mirror_form(post=True)
        mirror_valid = mirror_form.is_valid()
        desired_source = mirror_form.cleaned_data.get('test_source') if mirror_valid else None
        external_form = self.get_external_form(
            post=True,
            enabled_override=desired_source == ProblemMirrorForm.TEST_SOURCE_EXTERNAL,
        )
        data_form = self.get_data_form(post=True, reset=replace_dataset)
        valid_files = self.get_valid_files(data_form.instance, post=True)
        data_form.zip_valid = valid_files is not False
        valid_files = valid_files or []
        cases_formset = self.get_case_formset(valid_files, post=True, reset=replace_dataset)

        if self.check_valid(mirror_form, external_form, data_form, cases_formset):
            if desired_source != ProblemMirrorForm.TEST_SOURCE_LOCAL:
                mirror_form.save()
                if ExternalProblem is not None and (external_form.cleaned_data.get('enabled') or external_form.instance.pk):
                    external_form.save()
                self._data_source_only = True
                return HttpResponseRedirect(request.get_full_path())
            # A scoring-only edit lives entirely in DB: do not regenerate files
            # or emit storage dirty notifications for an unchanged test dataset.
            data_changes = set(data_form.changed_data) - {
                'checker_type', 'io_method', 'io_input_file', 'io_output_file',
            }
            for field in ('checker_args', 'grader_args'):
                try:
                    if json.loads(data_form.cleaned_data.get(field) or '{}') == json.loads(data_form.initial.get(field) or '{}'):
                        data_changes.discard(field)
                except (TypeError, ValueError):
                    pass
            external_changed = external_form.has_changed() and (
                external_form.cleaned_data.get('enabled') or external_form.instance.pk)
            if (not problem.is_mirror and not data_changes and
                    desired_source == ProblemMirrorForm.TEST_SOURCE_LOCAL and
                    not had_external_problem and
                    not (set(mirror_form.changed_data) - {'test_source'}) and not external_changed and
                    not cases_formset.deleted_forms and
                    any('batch_type' in form.changed_data for form in cases_formset) and
                    all(not (set(form.changed_data) - {'batch_type'}) or (
                        set(form.changed_data) <= {'batch_type', 'points'} and
                        form.initial.get('points') is None and form.cleaned_data.get('points') == 1
                    ) for form in cases_formset)):
                self._scoring_only = True
                self._save_cases_formset(problem, cases_formset)
                return HttpResponseRedirect(request.get_full_path())
            problem = mirror_form.save()
            data = data_form.save(commit=False)
            if replace_dataset:
                clear_inactive_problem_data(problem)
                # A fresh archive path cannot accidentally select the previous
                # foreign archive from an R2 snapshot that has not caught up.
                if data.zipfile and not data.zipfile._committed:
                    data.zipfile.name = '%s.zip' % uuid.uuid4().hex
            data.archive_source_problem = problem if data.zipfile else None
            data.save()
            if ExternalProblem is not None and external_form.instance.pk:
                external_form.save()
            if replace_dataset:
                ProblemTestCase.objects.filter(dataset=problem).delete()
            self._save_cases_formset(problem, cases_formset)
            cases = problem.cases.order_by('order')
            data.tests_applied_empty = not cases.exists()
            if data.tests_applied_empty:
                # An existing folder without init.yml also fences off a storage
                # restore that started before Apply and is still materializing.
                os.makedirs(problem_data_storage.path(problem.code), exist_ok=True)
            ProblemDataCompiler.generate(problem, data, cases, valid_files)
            return HttpResponseRedirect(request.get_full_path())
        return self.render_to_response(self.get_context_data(mirror_form=mirror_form,
                                                             data_form=data_form, cases_formset=cases_formset,
                                                             external_form=external_form,
                                                             valid_files=valid_files))

    put = post


@login_required
def problem_data_file(request, problem, path):
    object = get_object_or_404(Problem, code=problem)
    if not _can_download_problem_data(request.user, object):
        raise Http404()

    object = test_data_source(object)
    problem = object.code
    data = getattr(object, 'data_files', None)
    owned_dataset = bool(data and data.archive_source_problem_id == object.pk)
    empty = has_applied_empty_tests(object)
    if (owned_dataset or empty) and not object.is_manually_managed:
        # Old mirror files and old snapshot entries are not part of this dataset.
        active = {getattr(data, name).name for name in (
            'zipfile', 'generator', 'custom_checker', 'custom_grader', 'custom_header') if getattr(data, name)}
        if not empty:
            active.add(os.path.join(problem, 'init.yml'))
        if os.path.join(problem, path) not in active:
            raise Http404()
    problem_dir = problem_data_storage.path(problem)
    if os.path.commonpath((problem_data_storage.path(os.path.join(problem, path)), problem_dir)) != problem_dir:
        raise Http404()

    # If direct download is enabled, redirect to an R2 presigned URL.
    # This works even if the local archive has been evicted: the canonical
    # zipfile plus every other manifest file (checker, grader, init.yml, ...)
    # can be served straight from R2.
    if not empty and getattr(settings, 'STORAGE_DIRECT_DOWNLOAD_ENABLED', False):
        from judge.utils.storage_client import request_download_url
        usage = getattr(object, 'storage_usage', None)
        ready = bool(usage and (usage.r2_status or '').upper() == 'READY')
        is_canonical_zip = bool(data and data.zipfile and data.zipfile.name == os.path.join(problem, path))
        local_exists = problem_data_storage.exists(os.path.join(problem, path))
        if ready and ((is_canonical_zip and not owned_dataset) or not local_exists):
            if owned_dataset and (data.zipfile or not object.is_manually_managed):
                # Only a snapshot containing the current archive may supply
                # auxiliary files. Never issue a URL for a stale foreign snapshot.
                if not data.zipfile:
                    raise Http404()
                archive_path = data.zipfile.name.split('/', 1)[1]
                archive = request_download_url(str(object.pk), path=archive_path)
                if not archive or not archive.get('url'):
                    raise Http404()
                download = archive if is_canonical_zip else request_download_url(str(object.pk), path=path)
            else:
                download = request_download_url(str(object.pk), path=None if is_canonical_zip else path)
            if download and download.get('url'):
                return HttpResponseRedirect(download['url'])
            # If R2 fails, fall through to local file only when it still exists.
            if not problem_data_storage.exists(os.path.join(problem, path)):
                raise Http404()

    response = HttpResponse()

    if hasattr(settings, 'DMOJ_PROBLEM_DATA_INTERNAL'):
        url_path = '%s/%s/%s' % (settings.DMOJ_PROBLEM_DATA_INTERNAL, problem, path)
    else:
        url_path = None

    try:
        add_file_response(request, response, url_path, os.path.join(problem, path), problem_data_storage)
    except IOError:
        raise Http404()

    response['Content-Type'] = 'application/octet-stream'
    return response


def _storage_projection_ready_for_download(usage):
    return bool(usage and usage.downloadable and (usage.r2_status or '').upper() == 'READY')


@login_required
def problem_data_archive(request, problem):
    object = get_object_or_404(Problem, code=problem)
    if not _can_download_problem_data(request.user, object):
        raise Http404()

    object = test_data_source(object)
    problem = object.code
    data = getattr(object, 'data_files', None)
    usage = getattr(object, 'storage_usage', None)
    if data and data.archive_source_problem_id == object.pk and data.zipfile:
        return problem_data_file(request, problem, data.zipfile.name.split('/', 1)[1])
    if (not has_applied_empty_tests(object) and getattr(settings, 'STORAGE_DIRECT_DOWNLOAD_ENABLED', False)
            and _storage_projection_ready_for_download(usage)):
        from judge.utils.storage_client import request_download_url
        download = request_download_url(str(object.pk))
        if download and download.get('url'):
            return HttpResponseRedirect(download['url'])
        if not data or not data.zipfile or not problem_data_storage.exists(data.zipfile.name):
            raise Http404()

    if not data or not data.zipfile or '/' not in data.zipfile.name:
        raise Http404()
    _, path = data.zipfile.name.split('/', 1)
    return problem_data_file(request, problem, path)


@login_required
def search_external_problems(request, problem):
    problem_obj = get_object_or_404(Problem, code=problem)
    if not problem_obj.is_editable_by(request.user):
        raise Http404()
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': _('POST is required.')}, status=405)
    if ExternalJudgeConfig is None or ExternalJudgeClient is None:
        return JsonResponse({'ok': False, 'error': _('Virtual Judge is not configured on this site.')}, status=400)

    config_id = request.POST.get('config') or request.POST.get('config_id')
    oj = (request.POST.get('oj') or '').strip()
    problem_id = (request.POST.get('external_problem_id') or request.POST.get('problem_id') or '').strip()
    if not config_id or not (oj or problem_id):
        return JsonResponse({
            'ok': False,
            'error': _('Select a VJudge server and enter an OJ or problem ID to search.'),
        }, status=400)

    try:
        page = int(request.POST.get('page', 1))
    except (TypeError, ValueError):
        page = 1
    page = max(page, 1)
    page_size = 20

    config = get_object_or_404(ExternalJudgeConfig, id=config_id, is_active=True)
    try:
        result = ExternalJudgeClient(config).search_problems(
            oj=oj,
            problem_id=problem_id,
            page=page,
            page_size=page_size,
        )
    except ExternalJudgeError as exc:
        return JsonResponse({'ok': False, 'error': user_safe_message(exc)}, status=400)

    raw_items = result.get('items') if isinstance(result, dict) else []
    items = []
    for item in raw_items if isinstance(raw_items, list) else []:
        if not isinstance(item, dict):
            continue
        item_oj = str(item.get('oj') or '').strip()
        item_problem_id = str(item.get('problemId') or item.get('problem_id') or '').strip()
        if not item_oj or not item_problem_id:
            continue
        items.append({
            'oj': item_oj,
            'problem_id': item_problem_id,
            'title': str(item.get('title') or '').strip(),
            'source': str(item.get('source') or '').strip(),
        })

    try:
        total = max(int(result.get('total', len(items))), len(items))
    except (AttributeError, TypeError, ValueError):
        total = len(items)
    try:
        response_page = max(int(result.get('page', page)), 1)
    except (AttributeError, TypeError, ValueError):
        response_page = page

    return JsonResponse({
        'ok': True,
        'page': response_page,
        'page_size': page_size,
        'total': total,
        'items': items,
    })


@login_required
def verify_external_problem(request, problem):
    problem_obj = get_object_or_404(Problem, code=problem)
    if not problem_obj.is_editable_by(request.user):
        raise Http404()
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': _('POST is required.')}, status=405)
    if ExternalJudgeConfig is None or ExternalJudgeClient is None:
        return JsonResponse({'ok': False, 'error': _('Virtual Judge is not configured on this site.')}, status=400)

    config_id = request.POST.get('config') or request.POST.get('config_id')
    oj = (request.POST.get('oj') or '').strip()
    problem_id = (request.POST.get('external_problem_id') or request.POST.get('problem_id') or '').strip()
    if not config_id or not oj or not problem_id:
        return JsonResponse({'ok': False, 'error': _('Config, OJ, and problem ID are required.')}, status=400)

    config = get_object_or_404(ExternalJudgeConfig, id=config_id, is_active=True)
    try:
        client = ExternalJudgeClient(config)
        metadata = client.get_problem(oj, problem_id)
    except ExternalJudgeError as exc:
        return JsonResponse({'ok': False, 'error': user_safe_message(exc)}, status=400)
    if not isinstance(metadata, dict):
        metadata = {}

    languages = _extract_external_languages(metadata)
    if not languages:
        try:
            for oj_info in client.get_ojs() or []:
                if str(oj_info.get('oj', '')).lower() == oj.lower():
                    languages = _extract_external_languages(oj_info)
                    break
        except ExternalJudgeError:
            languages = []

    site_languages = list(Language.objects.filter(include_in_problem=True).order_by('name', 'key'))
    suggestions = []
    for entry in languages:
        vjudge_name = entry.get('name') or entry.get('text') or entry.get('id') or ''
        suggestions.append({
            'id': str(entry.get('id') or entry.get('value') or ''),
            'name': vjudge_name,
            'suggested_clueoj_key': _suggest_language_key(vjudge_name, site_languages),
        })

    return JsonResponse({
        'ok': True,
        'title': metadata.get('title') or metadata.get('name') or '',
        'oj': metadata.get('oj') or oj,
        'problemId': metadata.get('problemId') or problem_id,
        'languages': suggestions,
        'metadata': metadata,
    })


def _extract_external_languages(payload):
    if not isinstance(payload, dict):
        return []
    raw_languages = (
        payload.get('languages') or
        payload.get('languageMap') or
        payload.get('language_map') or
        []
    )
    if isinstance(raw_languages, dict):
        normalized = []
        for key, value in raw_languages.items():
            key = str(key)
            value = str(value)
            if key.isdigit() or not value.isdigit():
                normalized.append({'id': key, 'name': value})
            else:
                normalized.append({'id': value, 'name': key})
        return normalized
    if isinstance(raw_languages, list):
        normalized = []
        for entry in raw_languages:
            if isinstance(entry, dict):
                normalized.append(entry)
            elif entry:
                normalized.append({'id': str(entry), 'name': str(entry)})
        return normalized
    return []


def _suggest_language_key(vjudge_name, languages):
    normalized = _normalize_language_name(vjudge_name)
    if not normalized:
        return ''
    best_key = ''
    best_score = 0
    for language in languages:
        candidates = [language.key, language.name, language.common_name, language.short_name]
        for candidate in candidates:
            score = _language_match_score(normalized, _normalize_language_name(candidate))
            if score > best_score:
                best_score = score
                best_key = language.key
    return best_key if best_score >= 55 else ''


def _normalize_language_name(value):
    value = (value or '').lower()
    aliases = {
        'gnu g++': 'cpp',
        'g++': 'cpp',
        'c++': 'cpp',
        'python 3': 'python3',
        'pypy 3': 'pypy3',
    }
    for old, new in aliases.items():
        value = value.replace(old, new)
    return ''.join(ch for ch in value if ch.isalnum())


def _language_match_score(left, right):
    if not left or not right:
        return 0
    if left == right:
        return 100
    if left in right or right in left:
        return 75
    common = len(set(left) & set(right))
    return int(common / max(len(set(left)), len(set(right))) * 60)


@login_required
def problem_init_view(request, problem):
    problem = get_object_or_404(Problem, code=problem)
    if not _can_download_problem_data(request.user, problem):
        raise Http404()

    problem = test_data_source(problem)
    if has_applied_empty_tests(problem):
        raise Http404()

    try:
        with problem_data_storage.open(os.path.join(problem.code, 'init.yml'), 'rb') as f:
            data = utf8text(f.read()).rstrip('\n')
    except IOError:
        raise Http404()

    return render(request, 'problem/yaml.html', {
        'raw_source': data, 'highlighted_source': highlight_code(data, 'yaml'),
        'title': _('Generated init.yml for %s') % problem.name,
        'content_title': mark_safe(escape(_('Generated init.yml for %s')) % (
            format_html('<a href="{1}">{0}</a>', problem.name,
                        reverse('problem_detail', args=[problem.code])))),
    })
