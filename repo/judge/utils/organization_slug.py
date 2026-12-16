import logging
import os
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from functools import partial

import requests
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from reversion import revisions

from judge.models import Comment, CommentLock, Contest, Organization, Problem, Submission, problem_data_storage
from judge.utils.organization import ORGANIZATION_TIMEZONE, get_organization_code_prefix, \
    get_organization_problem_code_prefix
from judge.utils.problem_data import problem_data_lock
from judge.utils.subtask_scoring import test_data_edit

logger = logging.getLogger(__name__)

SLUG_CHANGE_INTERVAL = timedelta(days=7)


class OrganizationSlugError(ValidationError):
    pass


def slug_change_available_at(organization):
    if organization.slug_changed_at is not None:
        return organization.slug_changed_at + SLUG_CHANGE_INTERVAL
    return None


def format_slug_change_time(value):
    return '%s (UTC+7)' % date_format(timezone.localtime(value, ORGANIZATION_TIMEZONE), 'DATETIME_FORMAT')


def lock_organization_for_identifier(
    organization_id, identifier, prefix_error, *, get_prefix=get_organization_code_prefix,
):
    organization = Organization.objects.select_for_update().get(pk=organization_id)
    prefix = get_prefix(organization.slug)
    if prefix_error is not None and not identifier.startswith(prefix):
        raise OrganizationSlugError(prefix_error % {'prefix': prefix})
    return organization


def lock_organization_for_problem(organization_id, code):
    return lock_organization_for_identifier(
        organization_id, code, _('Problem code must start with %(prefix)s.'),
        get_prefix=get_organization_problem_code_prefix,
    )


def organization_slug_taken(organization):
    return Organization.objects.filter(slug=organization.slug).exclude(pk=organization.pk).exists()


def problem_code_conflict(code):
    return OrganizationSlugError(_('Problem code "%(code)s" is already in use.') % {'code': code})


def contest_key_conflict(key):
    return OrganizationSlugError(_('Contest key "%(key)s" is already in use.') % {'key': key})


def lock_related_objects(model, organization_id, user, shared_error):
    relation = model.organizations.through.objects
    owner_field = model._meta.model_name + '_id'
    ids = relation.filter(organization_id=organization_id).values(owner_field)
    objects = list(model.objects.select_for_update().filter(pk__in=ids).order_by('pk').defer('description'))
    shared_ids = set(relation.filter(**{owner_field + '__in': [obj.pk for obj in objects]})
                     .exclude(organization_id=organization_id).values_list(owner_field, flat=True))
    if any(obj.pk in shared_ids and not obj.is_editable_by(user) for obj in objects):
        raise OrganizationSlugError(shared_error)
    return objects


def plan_identifier_changes(objects, field, old_prefix, new_prefix, *, conflict, invalid_message, legacy_prefix=None):
    changes = []
    identifiers = set()
    for obj in objects:
        old = field.value_from_object(obj)
        suffix = old.removeprefix(old_prefix)
        if suffix == old and legacy_prefix:
            suffix = old.removeprefix(legacy_prefix)
        new = new_prefix + suffix
        if new == old:
            continue
        try:
            field.clean(new, obj)
        except ValidationError as exc:
            raise OrganizationSlugError(invalid_message % {'code': new, 'reason': ' '.join(exc.messages)}) from exc
        if new in identifiers:
            raise conflict(new)
        identifiers.add(new)
        changes.append((obj, old, new))

    occupied = (field.model.objects.filter(**{field.name + '__in': identifiers}).order_by(field.name)
                .values_list(field.name, flat=True).first())
    if occupied is not None:
        raise conflict(occupied)
    return changes


def move_comments(old_page, new_page):
    comments = Comment.objects.filter(page=old_page)
    cache_keys = ['comment_feed:%d' % pk for pk in comments.values_list('pk', flat=True)]
    comments.update(page=new_page)
    CommentLock.objects.filter(page=old_page).update(page=new_page)
    if cache_keys:
        transaction.on_commit(partial(cache.delete_many, cache_keys))


def refresh_local_judge(url):
    try:
        requests.post(url, timeout=5).raise_for_status()
    except requests.RequestException:
        logger.warning('Could not refresh the local judge problem inventory', exc_info=True)


class OrganizationSlugEdit:
    def __init__(self, locks):
        self.locks = locks
        self.lock_keys = set()
        self.moved_directories = []

    def rename_directory(self, old, new, *, lock_key):
        if lock_key not in self.lock_keys:
            self.locks.enter_context(problem_data_lock(lock_key))
            self.lock_keys.add(lock_key)
        if os.path.lexists(problem_data_storage.path(new)):
            raise OrganizationSlugError(_('The test data directory for "%(code)s" already exists.') % {'code': new})
        problem_data_storage.rename_locked(old, new)
        self.moved_directories.append((old, new))

    def rollback_directories(self):
        moved_directories, self.moved_directories = self.moved_directories, []
        rollback_errors = []
        for old, new in reversed(moved_directories):
            try:
                problem_data_storage.rename_locked(new, old)
            except OSError as exc:
                logger.exception('Could not restore problem directory from %s to %s', new, old)
                rollback_errors.append(exc)
        if rollback_errors:
            raise OrganizationSlugError(_('Could not restore all test data directories. Contact a site administrator.'))

    def apply(self, organization, previous_slug, user, *, apply_cooldown):
        current = Organization.objects.select_for_update().get(pk=organization.pk)
        organization.slug_changed_at = current.slug_changed_at
        if current.slug != previous_slug:
            raise OrganizationSlugError(_('The organization slug changed. Reload the page and try again.'))
        if current.slug == organization.slug:
            return
        available_at = slug_change_available_at(current)
        if apply_cooldown and available_at and timezone.now() < available_at:
            raise OrganizationSlugError(
                _('You can change this slug again on %(time)s.') % {'time': format_slug_change_time(available_at)},
            )
        if organization_slug_taken(organization):
            raise OrganizationSlugError(_('This organization slug is already in use.'))

        old_problem_prefix = get_organization_problem_code_prefix(current.slug)
        new_problem_prefix = get_organization_problem_code_prefix(organization.slug)
        old_contest_prefix = get_organization_code_prefix(current.slug)
        new_contest_prefix = get_organization_code_prefix(organization.slug)

        problem_changes = []
        if old_problem_prefix != new_problem_prefix:
            problems = lock_related_objects(
                Problem, current.pk, user,
                _('You need permission to edit every shared problem before changing the slug.'),
            )
            # Older problem codes used the same letter-only prefix as contests.
            problem_changes = plan_identifier_changes(
                problems, Problem._meta.get_field('code'), old_problem_prefix, new_problem_prefix,
                conflict=problem_code_conflict, invalid_message=_('Problem code "%(code)s" cannot be used: %(reason)s'),
                legacy_prefix=old_contest_prefix,
            )

        contest_changes = []
        if old_contest_prefix != new_contest_prefix:
            contests = lock_related_objects(
                Contest, current.pk, user,
                _('You need permission to edit every shared contest before changing the slug.'),
            )
            contest_changes = plan_identifier_changes(
                contests, Contest._meta.get_field('key'), old_contest_prefix, new_contest_prefix,
                conflict=contest_key_conflict, invalid_message=_('Contest key "%(code)s" cannot be used: %(reason)s'),
            )

        if problem_changes or contest_changes:
            self.rename_identifiers(current.pk, problem_changes, contest_changes)

        if apply_cooldown:
            organization.slug_changed_at = timezone.now()
        organization._organization_slug_changed = True

    def rename_identifiers(self, organization_id, problem_changes, contest_changes):
        affected_ids = [problem.pk for problem, _, _ in problem_changes]
        if Submission.objects.filter(
            Q(problem_id__in=affected_ids) | Q(problem__mirror_of_id__in=affected_ids),
            status__in=Submission.IN_PROGRESS_GRADING_STATUS,
        ).exists():
            raise OrganizationSlugError(_('Wait for active submissions to finish before changing the slug.'))

        ranking_keys = set()
        try:
            # Restoring an organization revision must never restore problem or contest rows.
            with revisions.create_revision(manage_manually=True, atomic=False):
                with test_data_edit(affected_ids):
                    for problem, old_code, new_code in problem_changes:
                        self.rename_problem(problem, old_code, new_code)
                for contest, old_key, new_key in contest_changes:
                    self.rename_contest(contest, old_key, new_key)
                    ranking_keys.update((old_key, new_key))
        except ValidationError as exc:
            raise OrganizationSlugError(exc.messages) from exc
        except OSError as exc:
            logger.warning('Could not rename test data for organization %s', organization_id, exc_info=True)
            raise OrganizationSlugError(_('Could not move the test data. Try again later.')) from exc

        ranking_keys.update(Contest.objects.filter(problems__pk__in=affected_ids).values_list('key', flat=True))
        if ranking_keys:
            from judge.tasks.contest import invalidate_contest_ranking
            for key in ranking_keys:
                transaction.on_commit(partial(invalidate_contest_ranking, key))

        refresh_url = getattr(settings, 'LOCAL_JUDGE_PROBLEM_REFRESH_URL', None)
        if problem_changes and refresh_url and not getattr(settings, 'STORAGE_CATALOG_SYNC_ENABLED', False):
            transaction.on_commit(lambda: refresh_local_judge(refresh_url))

    def rename_problem(self, problem, old_code, new_code):
        problem.code = new_code
        problem._organization_rename_old_code = old_code
        try:
            with transaction.atomic():
                problem.save(update_fields=['code'], rename_directory=self.rename_directory)
        except IntegrityError as exc:
            if Problem.objects.filter(code=new_code).exclude(pk=problem.pk).exists():
                raise problem_code_conflict(new_code) from exc
            raise
        for prefix in ('p:', 's:'):
            move_comments(prefix + old_code, prefix + new_code)

    def rename_contest(self, contest, old_key, new_key):
        contest.key = new_key
        try:
            with transaction.atomic():
                contest.save(update_fields=['key'])
        except IntegrityError as exc:
            if Contest.objects.filter(key=new_key).exclude(pk=contest.pk).exists():
                raise contest_key_conflict(new_key) from exc
            raise
        move_comments('c:' + old_key, 'c:' + new_key)


@contextmanager
def organization_slug_edit():
    """Keep directory moves reversible until the organization form transaction commits."""
    committed = False

    def mark_committed():
        nonlocal committed
        committed = True

    with ExitStack() as locks:
        edit = OrganizationSlugEdit(locks)
        try:
            with transaction.atomic():
                transaction.on_commit(mark_committed)
                try:
                    yield edit
                except BaseException:
                    edit.rollback_directories()
                    raise
        except BaseException:
            if not committed:
                edit.rollback_directories()
            raise
