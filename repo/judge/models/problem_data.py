import errno
import os
from contextlib import nullcontext

from django.core.validators import FileExtensionValidator
from django.db import models, transaction
from django.utils.translation import gettext_lazy as _

from judge.utils.problem_data import ProblemDataStorage, problem_data_lock, problem_data_lock_key_for_problem

__all__ = ['problem_data_storage', 'problem_directory_file', 'ProblemData', 'ProblemDataManifest', 'ProblemTestDataUsage',
           'ProblemTestCase', 'CHECKERS']

problem_data_storage = ProblemDataStorage()


def _problem_directory_file(code, filename):
    return os.path.join(code, os.path.basename(filename))


def problem_directory_file(data, filename):
    return _problem_directory_file(data.problem.code, filename)


CHECKERS = (
    ('standard', _('Standard')),
    ('bridged', _('Custom checker')),
    ('floats', _('Floats')),
    ('floatsabs', _('Floats (absolute)')),
    ('floatsrel', _('Floats (relative)')),
    ('identical', _('Byte identical')),
    ('linecount', _('Line-by-line')),
)

GRADERS = (
    ('standard', _('Standard')),
    ('interactive', _('Interactive')),
    ('signature', _('Function Signature Grading (IOI-style)')),
    ('output_only', _('Output Only')),
)

IO_METHODS = (
    ('standard', _('Standard Input/Output')),
    ('file', _('Via files')),
)

CUSTOM_CHECKERS = (
    ('themis', _('Themis checker')),
    ('testlib', _('Testlib checker')),
    ('cms', _('CMS checker')),
    ('coci', _('COCI checker')),
    ('peg', _('PEG checker')),
    ('default', _('DMOJ checker')),
)


class LockedTestDataQuerySet(models.QuerySet):
    def _problem_ids(self):
        field = 'dataset_id' if self.model.__name__ == 'ProblemTestCase' else 'problem_id'
        return self.values_list(field, flat=True)

    def update(self, **kwargs):
        from judge.utils.subtask_scoring import test_data_edit
        ids = list(self._problem_ids())
        field = 'dataset' if self.model.__name__ == 'ProblemTestCase' else 'problem'
        for name in (field, field + '_id'):
            value = kwargs.get(name)
            if value is not None:
                ids.append(value.pk if isinstance(value, models.Model) else value)
        with test_data_edit(ids):
            return super().update(**kwargs)

    def delete(self):
        from judge.utils.subtask_scoring import test_data_edit
        with test_data_edit(self._problem_ids()):
            return super().delete()

    def bulk_create(self, objs, **kwargs):
        from judge.utils.subtask_scoring import test_data_edit
        objs = list(objs)
        field = 'dataset_id' if self.model.__name__ == 'ProblemTestCase' else 'problem_id'
        with test_data_edit(getattr(obj, field) for obj in objs):
            return super().bulk_create(objs, **kwargs)


class ProblemData(models.Model):
    objects = LockedTestDataQuerySet.as_manager()
    # Migration-time fallback for historical results and externally managed data.
    legacy_batch_type = models.CharField(max_length=3, null=True, editable=False)
    batch_scoring_overrides = models.JSONField(default=dict, blank=True, editable=False)
    problem = models.OneToOneField('Problem', verbose_name=_('problem'), related_name='data_files',
                                   on_delete=models.CASCADE)
    archive_source_problem = models.ForeignKey(
        'Problem',
        verbose_name=_('archive source problem'),
        null=True,
        blank=True,
        related_name='archive_source_for',
        on_delete=models.SET_NULL,
        help_text=_('Original problem that owns this data archive for download permission checks.'),
    )
    zipfile = models.FileField(verbose_name=_('data zip file'), storage=problem_data_storage, null=True, blank=True,
                               upload_to=problem_directory_file)
    generator = models.FileField(verbose_name=_('generator file'), storage=problem_data_storage, null=True, blank=True,
                                 upload_to=problem_directory_file)
    output_prefix = models.IntegerField(verbose_name=_('output prefix length'), blank=True, null=True)
    output_limit = models.IntegerField(verbose_name=_('output limit length'), blank=True, null=True)
    feedback = models.TextField(verbose_name=_('init.yml generation feedback'), blank=True)
    tests_applied_empty = models.BooleanField(default=False, editable=False)
    checker = models.CharField(max_length=10, verbose_name=_('checker'), choices=CHECKERS, default='standard')
    grader = models.CharField(max_length=30, verbose_name=_('Grader'), choices=GRADERS, default='standard')
    unicode = models.BooleanField(verbose_name=_('enable unicode'), null=True, blank=True)
    nobigmath = models.BooleanField(verbose_name=_('disable bigInteger / bigDecimal'), null=True, blank=True)
    checker_args = models.TextField(verbose_name=_('checker arguments'), blank=True,
                                    help_text=_('Checker arguments as a JSON object.'))

    custom_checker = models.FileField(verbose_name=_('custom checker file'), storage=problem_data_storage,
                                      null=True,
                                      blank=True,
                                      upload_to=problem_directory_file,
                                      validators=[FileExtensionValidator(
                                          allowed_extensions=['cpp', 'pas', 'java'],
                                      )])

    custom_grader = models.FileField(verbose_name=_('custom grader file'), storage=problem_data_storage,
                                     null=True,
                                     blank=True,
                                     upload_to=problem_directory_file,
                                     validators=[FileExtensionValidator(allowed_extensions=['cpp'])])

    custom_header = models.FileField(verbose_name=_('custom header file'), storage=problem_data_storage,
                                     null=True,
                                     blank=True,
                                     upload_to=problem_directory_file,
                                     validators=[FileExtensionValidator(allowed_extensions=['h'])])

    grader_args = models.TextField(verbose_name=_('grader arguments'), blank=True,
                                   help_text=_('grader arguments as a JSON object'))

    __original_zipfile = None

    def __init__(self, *args, **kwargs):
        super(ProblemData, self).__init__(*args, **kwargs)
        self.__original_zipfile = self.zipfile

    def save(self, *args, **kwargs):
        from judge.utils.subtask_scoring import test_data_instance_edit
        with test_data_instance_edit(self, 'problem_id'):
            return self._save(*args, **kwargs)

    def _save(self, *args, **kwargs):
        zipfile_changed = self.zipfile != self.__original_zipfile
        original_zipfile = self.__original_zipfile
        original_name = getattr(original_zipfile, 'name', '') or ''
        current_name = getattr(self.zipfile, 'name', '') or ''
        # Do NOT delete the old zipfile before the new one is committed.
        # The old file is only removed after super().save() succeeds, so a crash
        # during save preserves the previous valid archive.
        pending_upload = any(
            isinstance(field, models.FileField) and getattr(self, field.name) and
            not getattr(self, field.name)._committed for field in self._meta.concrete_fields)
        # Policy/provenance edits only write DB rows; they must not wait for a root grader's file lock.
        file_lock = problem_data_lock('problem:%s' % self.problem_id) if pending_upload else nullcontext()
        with file_lock:
            result = super(ProblemData, self).save(*args, **kwargs)
        should_delete_original = (
            zipfile_changed and original_zipfile and original_name and original_name != current_name and
            not original_name.lower().endswith('.zip')
        )
        if should_delete_original:
            def delete_original_zipfile():
                try:
                    original_zipfile.delete(save=False)
                except OSError:
                    pass
            transaction.on_commit(delete_original_zipfile)
        self.__original_zipfile = self.zipfile
        if zipfile_changed:
            from judge.utils.storage_client import notify_problem_dirty_on_commit
            notify_problem_dirty_on_commit(self.problem)
        return result

    def has_yml(self):
        if self.tests_applied_empty and not self.problem.is_manually_managed:
            return False
        return problem_data_storage.exists('%s/init.yml' % self.problem.code)

    def _update_code(self, original, new, rename_directory):
        try:
            rename_directory(
                original,
                new,
                lock_key=problem_data_lock_key_for_problem(self.problem),
            )
        except OSError as e:
            if e.errno != errno.ENOENT:
                raise
        if self.zipfile:
            self.zipfile.name = _problem_directory_file(new, self.zipfile.name)
        if self.generator:
            self.generator.name = _problem_directory_file(new, self.generator.name)
        if self.custom_checker:
            self.custom_checker.name = _problem_directory_file(new, self.custom_checker.name)
        if self.custom_grader:
            self.custom_grader.name = _problem_directory_file(new, self.custom_grader.name)
        if self.custom_header:
            self.custom_header.name = _problem_directory_file(new, self.custom_header.name)
        self.save()
        from judge.utils.storage_client import notify_problem_dirty_on_commit
        notify_problem_dirty_on_commit(self.problem)
    _update_code.alters_data = True


class ProblemDataManifest(models.Model):
    """Current publication only; storage generations are not grading versions."""

    problem = models.OneToOneField('Problem', related_name='remote_data', on_delete=models.CASCADE)
    manifest = models.JSONField(default=dict)
    sha256 = models.CharField(max_length=64, blank=True, default='')
    ready_sha256 = models.CharField(max_length=64, blank=True, default='')


class ProblemTestDataUsage(models.Model):
    """Size of the last applied test data for a root problem."""

    problem = models.OneToOneField(
        'Problem', primary_key=True, related_name='test_data_usage', on_delete=models.CASCADE,
    )
    size_bytes = models.PositiveBigIntegerField()


class ProblemTestCase(models.Model):
    objects = LockedTestDataQuerySet.as_manager()
    BATCH_TYPE_CHOICES = (('min', _('Min')), ('sum', _('Sum')))
    dataset = models.ForeignKey('Problem', verbose_name=_('problem data set'), related_name='cases',
                                on_delete=models.CASCADE)
    order = models.IntegerField(verbose_name=_('case position'))
    type = models.CharField(max_length=1, verbose_name=_('case type'),
                            choices=(('C', _('Normal case')),
                                     ('S', _('Batch start')),
                                     ('E', _('Batch end'))),
                            default='C')
    input_file = models.CharField(max_length=100, verbose_name=_('input file name'), blank=True)
    output_file = models.CharField(max_length=100, verbose_name=_('output file name'), blank=True)
    generator_args = models.TextField(verbose_name=_('generator arguments'), blank=True)
    points = models.IntegerField(verbose_name=_('point value'), blank=True, null=True)
    batch_type = models.CharField(max_length=3, choices=BATCH_TYPE_CHOICES, default='sum',
                                  verbose_name=_('batch scoring'))
    is_pretest = models.BooleanField(verbose_name=_('case is pretest?'))
    output_prefix = models.IntegerField(verbose_name=_('output prefix length'), blank=True, null=True)
    output_limit = models.IntegerField(verbose_name=_('output limit length'), blank=True, null=True)
    checker = models.CharField(max_length=10, verbose_name=_('checker'), choices=CHECKERS, blank=True)
    checker_args = models.TextField(verbose_name=_('checker arguments'), blank=True,
                                    help_text=_('Checker arguments as a JSON object.'))

    def save(self, *args, **kwargs):
        from judge.utils.subtask_scoring import test_data_instance_edit
        with test_data_instance_edit(self, 'dataset_id'):
            return super().save(*args, **kwargs)
