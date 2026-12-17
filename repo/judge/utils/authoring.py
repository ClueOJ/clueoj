"""Authoring operations for ClueOJ problems."""

import json
from pathlib import PurePosixPath
from urllib.parse import urlsplit
from zipfile import ZipFile

import reversion
from django import forms
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError
from django.http import Http404
from django.utils import timezone

from judge.models import Language, Problem, ProblemData, ProblemGroup, ProblemTestCase, ProblemType, Profile
from judge.models.problem_data import CUSTOM_CHECKERS
from judge.utils.invocations import upload_sources
from judge.utils.problem_data import ProblemDataCompiler
from judge.utils.problem_data_apply import archived_test_data_usage, edit_problem_data, finish_problem_data_apply
from judge.utils.test_data_lock import locked_problem
from judge.utils.url import URL_VALIDATOR

CASE_ROW_LIMIT = 9999
CHECKER_FIELDS = ('checker', 'checker_type', 'treat_checker_points_as_percentage')
CHECKER_LANGUAGES = {'.cpp': 'CPP17', '.pas': 'PAS', '.java': 'JAVA8'}


class AuthoringConflict(ValidationError):
    pass


def check_authoring_problem_metadata(problem):
    if problem.is_organization_private or problem.has_external_problem or problem.is_manually_managed:
        raise Http404()


def check_authoring_problem(problem):
    if problem.is_mirror:
        raise Http404()
    check_authoring_problem_metadata(problem)


def check_fields(data, *, required=(), optional=()):
    if not isinstance(data, dict):
        raise ValidationError('Expected a JSON object.')
    missing = set(required) - data.keys()
    unknown = data.keys() - set(required) - set(optional)
    errors = []
    if missing:
        errors.append('Missing fields: %s' % ', '.join(sorted(missing)))
    if unknown:
        errors.append('Unknown fields: %s' % ', '.join(sorted(unknown)))
    if errors:
        raise ValidationError(errors)


def text_field(value, label, max_length, *, allow_blank=False):
    if (not isinstance(value, str) or (not allow_blank and not value.strip()) or
            len(value) > max_length or '\0' in value):
        kind = 'text' if allow_blank else 'nonempty text'
        raise ValidationError('%s must be %s of at most %s characters.' % (label, kind, max_length))
    try:
        value.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise ValidationError('%s must contain valid UTF-8 text.' % label) from exc
    return value


class DraftProblemForm(forms.ModelForm):
    class Meta:
        model = Problem
        fields = ('code', 'name', 'description', 'time_limit', 'memory_limit', 'points', 'partial')


def requested_taxonomy(data):
    taxonomy = {}
    if 'group_id' in data:
        group_id = data['group_id']
        if type(group_id) is not int or group_id < 1:
            raise ValidationError('group_id must be a positive integer.')
        group = ProblemGroup.objects.filter(pk=group_id).first()
        if group is None:
            raise ValidationError('Unknown problem group. Use an ID from the taxonomy list.')
        taxonomy['group'] = group
    if 'type_ids' in data:
        ids = data['type_ids']
        if not isinstance(ids, list) or any(type(pk) is not int or pk < 1 for pk in ids):
            raise ValidationError('type_ids must be a list of positive integers.')
        types = ProblemType.objects.in_bulk(set(ids))
        if set(ids) != types.keys():
            raise ValidationError('Unknown problem type. Use IDs from the taxonomy list.')
        taxonomy['types'] = list(types.values())
    return taxonomy


def create_problem_draft(user, data):
    check_fields(data, required=('code', 'name', 'description'),
                 optional=('time_limit', 'memory_limit', 'points', 'partial', 'languages', 'group_id', 'type_ids'))
    if 'partial' in data and type(data['partial']) is not bool:
        raise ValidationError('partial must be a boolean.')
    for key, maximum in (('code', 32), ('name', 100), ('description', 1000000)):
        text_field(data[key], key, maximum)
    form = DraftProblemForm({'time_limit': 1, 'memory_limit': 65536, 'points': 10, 'partial': True, **data})
    if not form.is_valid():
        if form.has_error('code', 'unique'):
            raise AuthoringConflict('This problem code already exists.')
        raise ValidationError(form.errors.as_data())
    problem = form.save(commit=False)
    taxonomy = requested_taxonomy(data)
    group = taxonomy.get('group')
    if group is None:
        group = ProblemGroup.objects.filter(name='Uncategorized').first() or ProblemGroup.objects.order_by('pk').first()
    if group is None:
        raise AuthoringConflict('Create a problem category before creating a draft.')
    problem.group = group
    problem.is_public = problem.is_organization_private = False
    problem.date = timezone.now()
    languages = Language.objects.filter(include_in_problem=True)
    if 'languages' in data:
        requested = data['languages']
        if not isinstance(requested, list) or not requested or any(not isinstance(key, str) for key in requested):
            raise ValidationError('languages must be a nonempty list of language keys.')
        languages = Language.objects.filter(key__in=requested)
        if set(languages.values_list('key', flat=True)) != set(requested):
            raise ValidationError('One or more language keys are unknown.')
    try:
        with reversion.create_revision(atomic=True):
            problem.save()
            problem.allowed_languages.set(languages)
            if 'types' in taxonomy:
                problem.types.set(taxonomy['types'])
            else:
                default_type = ProblemType.objects.filter(name='uncategorized').first()
                if default_type is not None:
                    problem.types.add(default_type)
            superusers = get_user_model().objects.filter(is_superuser=True)
            curators = [Profile.objects.get_or_create(user=account)[0] for account in superusers]
            problem.curators.set(curators)
            reversion.set_user(user)
            reversion.set_comment('Created via the authoring API')
    except IntegrityError:
        if Problem.objects.filter(code=problem.code).exists():
            raise AuthoringConflict('This problem code already exists.') from None
        raise
    return problem


def update_problem_draft(user, problem, data):
    check_fields(data, optional=('group_id', 'type_ids', 'points', 'name', 'description', 'pdf_url'))
    if not data:
        raise ValidationError('Provide at least one field to update.')
    with locked_problem(problem.pk) as current, reversion.create_revision(atomic=False):
        check_authoring_problem_metadata(current)
        taxonomy = requested_taxonomy(data)
        updates = {}
        if 'group' in taxonomy:
            updates['group_id'] = taxonomy['group'].pk
        if 'points' in data:
            if type(data['points']) not in (int, float):
                raise ValidationError('points must be a number.')
            points_field = Problem._meta.get_field('points')
            updates['points'] = points_field.clean(forms.FloatField().clean(str(data['points'])), current)
        if 'name' in data:
            name_field = Problem._meta.get_field('name')
            name = text_field(data['name'], 'name', name_field.max_length).strip()
            updates['name'] = name_field.clean(name, current)
        if 'description' in data:
            description = text_field(data['description'], 'description', 1000000, allow_blank=True)
            updates['description'] = Problem._meta.get_field('description').clean(description, current)
        if 'pdf_url' in data:
            field = Problem._meta.get_field('pdf_url')
            value = text_field(data['pdf_url'], 'pdf_url', field.max_length, allow_blank=True).strip()
            if '\\' in value or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
                raise ValidationError('pdf_url must be an HTTP(S) URL or a local path.')
            parts = urlsplit(value)
            if parts.scheme:
                URL_VALIDATOR(value)
            elif value.startswith('//'):
                raise ValidationError('pdf_url must be an HTTP(S) URL or a local path.')
            updates['pdf_url'] = value
        changes = {field: value for field, value in updates.items() if getattr(current, field) != value}
        if changes:
            for field, value in changes.items():
                setattr(current, field, value)
            current.save(update_fields=changes.keys())
        types_changed = False
        if 'types' in taxonomy:
            types_changed = {problem_type.pk for problem_type in taxonomy['types']} != set(
                current.types.values_list('pk', flat=True),
            )
            if types_changed:
                current.types.set(taxonomy['types'])
        if changes or types_changed:
            reversion.add_to_revision(current)
            reversion.set_user(user)
            reversion.set_comment('Updated problem metadata via the authoring API')
        return current


def archive_members(upload):
    files = set()
    with ZipFile(upload) as archive:
        for entry in archive.infolist():
            name = entry.orig_filename.removesuffix('/') if entry.is_dir() else entry.orig_filename
            if ('\\' in name or '\0' in name or ':' in name or
                    any(part in ('', '.', '..') for part in name.split('/'))):
                raise ValidationError('Invalid ZIP path: %s' % name)
            if not entry.is_dir():
                if name in files or entry.flag_bits & 1:
                    raise ValidationError('Duplicate or encrypted ZIP entry: %s' % name)
                files.add(name)
    upload.seek(0)
    return files


def case_rows_for_groups(groups, files):
    if not isinstance(groups, list) or not groups:
        raise ValidationError('groups must be a nonempty ordered list.')
    rows = []
    for index, group in enumerate(groups, 1):
        check_fields(group, required=('points', 'mode', 'tests'))
        points, mode, tests = group['points'], group['mode'], group['tests']
        if type(points) is not int or not 0 <= points <= 2147483647:
            raise ValidationError('Group %s points must be a non-negative 32-bit integer.' % index)
        if mode not in ('sum', 'min') or not isinstance(tests, list) or not tests:
            raise ValidationError('Group %s needs mode sum or min and at least one test.' % index)
        if len(rows) + len(tests) + 2 > CASE_ROW_LIMIT:
            raise ValidationError('The dataset exceeds the %s-row testcase limit.' % CASE_ROW_LIMIT)
        rows.append({'type': 'S', 'points': points, 'batch_type': mode})
        for test in tests:
            check_fields(test, required=('input', 'output'), optional=('weight',) if mode == 'sum' else ())
            input_file = text_field(test['input'], 'Input path', 100)
            output_file = text_field(test['output'], 'Output path', 100)
            for path in (input_file, output_file):
                if path not in files:
                    raise ValidationError('Group %s refers to a file missing from the ZIP: %s' % (index, path))
            weight = test.get('weight', 1)
            if type(weight) is not int or not 0 <= weight <= 2147483647:
                raise ValidationError('Group %s test weights must be non-negative 32-bit integers.' % index)
            rows.append({'type': 'C', 'input_file': input_file, 'output_file': output_file, 'points': weight})
        rows.append({'type': 'E'})
    return rows


def editable_test_data(problem):
    if archived_test_data_usage(problem) is not None:
        raise AuthoringConflict('Restore the archived tests from R2 before applying changes.')
    data = ProblemData.objects.filter(problem=problem).first() or ProblemData(problem=problem)
    if data.archive_source_problem_id not in (None, problem.pk):
        raise AuthoringConflict('This problem uses an archive owned by another problem.')
    return data


def configure_checker(data, options, upload):
    check_fields(options, optional=CHECKER_FIELDS)
    if not options and upload is None:
        return
    checker = options.get('checker', 'bridged' if upload is not None else data.checker)
    field = ProblemData._meta.get_field('checker')
    checker = field.clean(checker, data)
    percentage_key = 'treat_checker_points_as_percentage'
    if checker != 'bridged':
        if upload is not None or 'checker_type' in options or percentage_key in options:
            raise ValidationError('Custom checker settings require checker=bridged.')
        if data.checker != checker:
            data.checker_args = ''
        data.checker = checker
        return

    args = json.loads(data.checker_args or '{}') if data.checker == 'bridged' else {}
    if not isinstance(args, dict):
        raise ValidationError('Checker arguments must be a JSON object.')
    checker_type = forms.ChoiceField(choices=CUSTOM_CHECKERS).clean(options.get('checker_type', args.get('type', 'default')))
    if percentage_key in options:
        percentage = options[percentage_key]
        if type(percentage) is not bool or checker_type != 'testlib':
            raise ValidationError('treat_checker_points_as_percentage requires a boolean and a Testlib checker.')
        args[percentage_key] = percentage
    if checker_type != 'testlib':
        args.pop(percentage_key, None)

    if upload is not None:
        field = ProblemData._meta.get_field('custom_checker')
        suffix = PurePosixPath(upload.name).suffix
        field.run_validators(upload)
        if suffix not in CHECKER_LANGUAGES:
            raise ValidationError('Custom checker filenames must end in .cpp, .pas or .java.')
        target = field.generate_filename(data, upload.name)
        other_files = (data.generator.name, data.custom_grader.name, data.custom_header.name)
        if target in other_files or (target != data.custom_checker.name and field.storage.exists(target)):
            raise ValidationError('A test data file already uses this checker filename.')
        data.custom_checker.save(upload.name, upload, save=False)
        args.update(files=PurePosixPath(data.custom_checker.name).name, lang=CHECKER_LANGUAGES[suffix])
    elif not data.custom_checker or not data.custom_checker.storage.exists(data.custom_checker.name):
        raise ValidationError('Upload a custom checker file before selecting a custom checker.')
    else:
        path = PurePosixPath(data.custom_checker.name)
        if path.suffix not in CHECKER_LANGUAGES:
            raise ValidationError('Custom checker filenames must end in .cpp, .pas or .java.')
        args.setdefault('files', path.name)
        args.setdefault('lang', CHECKER_LANGUAGES[path.suffix])
    args['type'] = checker_type
    data.checker = checker
    data.checker_args = json.dumps(args)


def update_test_checker(problem, options, custom_checker=None):
    if problem.is_locked:
        raise AuthoringConflict('Unlock the tests before changing the checker.')
    if not options and custom_checker is None:
        raise ValidationError('Provide at least one checker setting or a custom checker file.')
    with edit_problem_data(problem, writes_files=True, check_problem=check_authoring_problem) as current:
        data = editable_test_data(current)
        cases = current.cases.order_by('order')
        if not data.pk or not cases.exists():
            raise AuthoringConflict('Apply test data before updating its checker separately.')
        files = []
        if data.zipfile:
            with data.zipfile.open('rb') as upload, ZipFile(upload) as archive:
                files = archive.namelist()
        configure_checker(data, options, custom_checker)
        ProblemDataCompiler.generate(current, data, cases, files)
        finish_problem_data_apply(current)


def apply_test_data(problem, upload, groups, checker_settings, custom_checker=None):
    if problem.is_locked:
        raise AuthoringConflict('Unlock the tests before replacing them.')
    files = archive_members(upload)
    rows = case_rows_for_groups(groups, files)
    with edit_problem_data(problem, writes_files=True, check_problem=check_authoring_problem) as current:
        data = editable_test_data(current)
        configure_checker(data, checker_settings, custom_checker)
        upload.name = 'authoring-tests.zip'
        data.zipfile = upload
        data.archive_source_problem = current
        data.tests_applied_empty = False
        data.save()
        current.cases.all().delete()
        ProblemTestCase.objects.bulk_create([
            ProblemTestCase(dataset=current, order=order, is_pretest=False, **row)
            for order, row in enumerate(rows, 1)
        ])
        ProblemDataCompiler.generate(current, data, current.cases.order_by('order'), files)
        finish_problem_data_apply(current)


def configure_sources(user, problem, configs):
    if not isinstance(configs, list) or not configs:
        raise ValidationError('sources must be a nonempty list.')
    configurations, uploads = {}, []
    for config in configs:
        check_fields(config, required=('filename', 'source', 'language', 'overall'), optional=('subtasks',))
        filename = text_field(config['filename'], 'Source filename', 255)
        if filename in ('.', '..') or filename != PurePosixPath(filename).name or '\\' in filename:
            raise ValidationError('Source filenames must be basenames.')
        if filename in configurations:
            raise ValidationError('Source filenames must be unique basenames.')
        source = text_field(config['source'], 'Source code', 65536)
        subtasks = config.get('subtasks', {})
        if not isinstance(subtasks, dict) or any(not isinstance(value, str) for value in subtasks.values()):
            raise ValidationError('subtasks must map group numbers to expectation codes.')
        configurations[filename] = {
            'language': text_field(config['language'], 'Language key', 32),
            'overall': text_field(config['overall'], 'Overall expectation', 5),
            'subtasks': subtasks,
        }
        uploads.append(SimpleUploadedFile(filename, source.encode('utf-8')))
    return upload_sources(user, problem, uploads, configurations=configurations, check_problem=check_authoring_problem)
