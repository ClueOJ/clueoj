import errno
import os
from functools import partial
from typing import Optional
from uuid import uuid4

from django.conf import settings
from django.contrib.flatpages.models import FlatPage
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils.translation import gettext as _
from django.core.cache import cache
from django.core.cache.utils import make_template_fragment_key
from django.db import transaction
from django.db.models import Exists, F
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver
from registration.models import RegistrationProfile
from registration.signals import user_registered

from judge.caching import NAVIGATION_BAR_CACHE_KEY, finished_submission
from judge.contest_export.changes import mark as mark_export
from judge.models import BlogPost, Comment, Contest, ContestAnnouncement, ContestSubmission, EFFECTIVE_MATH_ENGINES, \
    ExamCategory, ExamScoreMilestone, ExamTag, ExamTagProblemPoint, Judge, Language, License, MiscConfig, \
    NavigationBar, Organization, Problem, ProblemData, Profile, Submission, WebAuthnCredential
from judge.tasks import on_new_comment, rebuild_exam_progress_for_exam, rebuild_exams_snapshots, \
    sync_exam_progress_for_user_problem
from judge.utils.exams import pending_snapshot_key
from judge.utils.submission_counts import refresh_profile_submission_counts, refresh_submission_counts
from judge.views.register import RegistrationView


@receiver(m2m_changed, sender=Problem.banned_judges.through)
def validate_problem_judge_bans(sender, instance, action, reverse, pk_set, using, **kwargs):
    if action != 'pre_add' or not pk_set:
        return
    # Serialize with root-to-mirror changes, including writes via Judge.banned_problems.
    problem_ids = pk_set if reverse else [instance.pk]
    sources = (Problem.objects.using(using).select_for_update().filter(pk__in=problem_ids)
               .order_by('pk').values_list('mirror_of_id', flat=True))
    if any(source is not None for source in sources):
        raise ValidationError(_('Judge bans can only be set on the root problem.'))


@receiver(pre_delete, sender=Problem)
@receiver(pre_delete, sender=ProblemData)
@receiver(pre_delete, sender='judge.ProblemTestCase')
@receiver(pre_delete, sender='judge.LanguageLimit')
def locked_test_data_delete(sender, instance, **kwargs):
    from judge.utils.subtask_scoring import test_data_edit
    problem_id = instance.pk if sender is Problem else getattr(instance, 'dataset_id', None) or instance.problem_id
    with test_data_edit([problem_id]):
        pass


def get_pdf_path(basename: str) -> Optional[str]:
    if not settings.DMOJ_PDF_PROBLEM_CACHE:
        return None

    return os.path.join(settings.DMOJ_PDF_PROBLEM_CACHE, basename)


def unlink_if_exists(file):
    try:
        os.unlink(file)
    except OSError as e:
        if e.errno != errno.ENOENT:
            raise


def queue_exams_snapshot_rebuild():
    def _enqueue():
        # Only coalesce commits until the worker starts reading. The timeout
        # is a fallback for a lost task, not the length of the batch.
        key = pending_snapshot_key()
        revision = uuid4().hex
        if not cache.add(key, revision, timeout=60):
            return
        try:
            result = rebuild_exams_snapshots.apply_async(kwargs={'revision': revision}, countdown=2)
        except Exception:
            if cache.get(key) == revision:
                cache.delete(key)
            raise
        cache.set('exams:snapshot:last_task', result.id, 86400)

    transaction.on_commit(_enqueue)


def queue_exam_progress_rebuild(exam_tag_id):
    if not exam_tag_id:
        return
    cache_key = f'exams:progress:queued:{exam_tag_id}'

    def _enqueue():
        if cache.add(cache_key, 1, 10):
            rebuild_exam_progress_for_exam.apply_async(args=[exam_tag_id], countdown=2)

    transaction.on_commit(_enqueue)


def _exam_tag_ids_for_problem(problem_id):
    exam_tag_ids = set(
        Problem.exam_tags.through.objects
        .filter(problem_id=problem_id)
        .values_list('examtag_id', flat=True),
    )
    exam_tag_ids |= set(
        ExamTagProblemPoint.objects
        .filter(problem_id=problem_id)
        .values_list('exam_tag_id', flat=True),
    )
    return exam_tag_ids


@receiver(post_save, sender=Problem)
def problem_update(sender, instance, **kwargs):
    if kwargs.get('raw'):
        using = kwargs['using']
        transaction.on_commit(partial(refresh_submission_counts, [instance.pk], using=using), using=using)
    if hasattr(instance, '_updating_stats_only'):
        return
    old_code = getattr(instance, '_organization_rename_old_code', None)
    snapshot_changed = instance.__dict__.pop('_exam_snapshot_changed', True)
    if old_code is not None:
        transaction.on_commit(lambda: invalidate_problem(instance, old_code, snapshot_changed))
    else:
        invalidate_problem(instance, snapshot_changed=snapshot_changed)


def invalidate_problem(instance, old_code=None, snapshot_changed=True):
    related_problem_ids = set(getattr(instance, '_mirror_cache_related_ids', set()) or set())
    related_problem_ids.add(instance.id)

    cache.delete_many([
        make_template_fragment_key('submission_problem', (problem_id,))
        for problem_id in related_problem_ids
    ] + [
        make_template_fragment_key('problem_feed', (problem_id,))
        for problem_id in related_problem_ids
    ] + [
        'problem_tls:%s' % problem_id
        for problem_id in related_problem_ids
    ] + [
        'problem_mls:%s' % problem_id
        for problem_id in related_problem_ids
    ])
    cache.delete_many([
        make_template_fragment_key('problem_html_v2', (problem_id, engine, lang))
        for problem_id in related_problem_ids
        for lang, _ in settings.LANGUAGES
        for engine in EFFECTIVE_MATH_ENGINES
    ])
    cache.delete_many([
        make_template_fragment_key('problem_authors', (problem_id, lang))
        for problem_id in related_problem_ids
        for lang, _ in settings.LANGUAGES
    ])
    cache.delete_many([
        'generated-meta-problem:%s:%d' % (lang, problem_id)
        for problem_id in related_problem_ids
        for lang, _ in settings.LANGUAGES
    ])

    for problem_id in related_problem_ids:
        problem_code = instance.code
        if problem_id != instance.id:
            problem_code = Problem.objects.filter(pk=problem_id).values_list('code', flat=True).first()
        if not problem_code:
            continue
        for lang, _ in settings.LANGUAGES:
            cached_pdf_filename = get_pdf_path('%s.%s.pdf' % (problem_code, lang))
            if cached_pdf_filename is not None:
                unlink_if_exists(cached_pdf_filename)
    if old_code is not None:
        for lang, _ in settings.LANGUAGES:
            cached_pdf_filename = get_pdf_path('%s.%s.pdf' % (old_code, lang))
            if cached_pdf_filename is not None:
                unlink_if_exists(cached_pdf_filename)
    exam_tag_ids = _exam_tag_ids_for_problem(instance.id)
    if exam_tag_ids and snapshot_changed:
        queue_exams_snapshot_rebuild()
    for exam_tag_id in exam_tag_ids:
        queue_exam_progress_rebuild(exam_tag_id)


@receiver(pre_delete, sender=Problem)
def problem_pre_delete(sender, instance, **kwargs):
    instance._exam_tag_ids_before_delete = _exam_tag_ids_for_problem(instance.id)
    if getattr(settings, 'STORAGE_CATALOG_SYNC_ENABLED', False):
        instance._storage_organization_id_before_delete = instance.organizations.order_by(
            'pk',
        ).values_list('pk', flat=True).first()


@receiver(post_delete, sender=Problem)
def problem_delete(sender, instance, **kwargs):
    from judge.utils.storage_client import notify_problem_deleted_on_commit
    notify_problem_deleted_on_commit(instance)
    exam_tag_ids = set(getattr(instance, '_exam_tag_ids_before_delete', set()))
    if exam_tag_ids:
        queue_exams_snapshot_rebuild()
    for exam_tag_id in exam_tag_ids:
        queue_exam_progress_rebuild(exam_tag_id)


@receiver(m2m_changed, sender=Problem.organizations.through)
@receiver(m2m_changed, sender=Contest.organizations.through)
def lock_organizations_for_slug_edit(sender, instance, action, reverse, pk_set, using, **kwargs):
    if action not in ('pre_add', 'pre_remove', 'pre_clear'):
        return
    org_ids = {instance.pk} if reverse else pk_set
    if org_ids is None:
        org_ids = instance.organizations.using(using).values('pk')
    list(Organization.objects.using(using).select_for_update().filter(pk__in=org_ids)
         .order_by('pk').values_list('pk', flat=True))


@receiver(m2m_changed, sender=Problem.organizations.through)
def problem_organizations_changed(sender, instance, action, reverse, pk_set, using, **kwargs):
    if not getattr(settings, 'STORAGE_CATALOG_SYNC_ENABLED', False):
        return
    if reverse and action == 'pre_clear':
        instance._storage_problem_ids_before_clear = tuple(sender.objects.using(using).filter(
            organization_id=instance.pk,
        ).values_list('problem_id', flat=True))
        return
    if action not in ('post_add', 'post_remove', 'post_clear'):
        return
    if not reverse:
        problem_ids = (instance.pk,)
    elif action == 'post_clear':
        problem_ids = getattr(instance, '_storage_problem_ids_before_clear', ())
    else:
        problem_ids = tuple(pk_set or ())
    if not problem_ids:
        return

    def notify():
        from judge.utils.problem_organization import problem_organization
        from judge.utils.storage_client import notify_problem_dirty, problem_catalog_payload

        problems = Problem.objects.using(using).filter(pk__in=problem_ids).annotate(
            reporting_organization_id=problem_organization(),
        )
        for problem in problems.iterator(chunk_size=500):
            notify_problem_dirty(problem.pk, problem.code, catalog=problem_catalog_payload(problem))

    transaction.on_commit(notify, using=using)


@receiver(post_save, sender=Profile)
def profile_update(sender, instance, **kwargs):
    if kwargs.get('raw') and not kwargs['created']:
        using = kwargs['using']
        transaction.on_commit(partial(refresh_profile_submission_counts, instance.pk, using=using), using=using)
    if hasattr(instance, '_updating_stats_only'):
        return

    cache.delete_many([make_template_fragment_key('user_about', (instance.id, engine))
                       for engine in EFFECTIVE_MATH_ENGINES])


@receiver(post_delete, sender=WebAuthnCredential)
def webauthn_delete(sender, instance, **kwargs):
    profile = instance.user
    if profile.webauthn_credentials.count() == 0:
        profile.is_webauthn_enabled = False
        profile.save(update_fields=['is_webauthn_enabled'])


@receiver(post_save, sender=Contest)
def contest_update(sender, instance, **kwargs):
    if hasattr(instance, '_updating_stats_only'):
        return

    if not (kwargs.get('update_fields') and kwargs['update_fields'] <= {'user_count', 'virtual_count'}):
        mark_export(instance.pk)
    keys = ['generated-meta-contest:%d' % instance.id] + [
        make_template_fragment_key('contest_html', (instance.id, engine)) for engine in EFFECTIVE_MATH_ENGINES
    ]
    if kwargs.get('update_fields') == {'key'}:
        transaction.on_commit(lambda: cache.delete_many(keys))
    else:
        cache.delete_many(keys)


@receiver(post_save, sender=ExamTag)
def exam_tag_update(sender, instance, **kwargs):
    fields = kwargs.get('update_fields')
    if fields == {'milestone_source_note'}:
        return
    if not instance.is_public and (kwargs['created'] or (fields and 'is_public' not in fields)):
        return
    queue_exams_snapshot_rebuild()


@receiver(post_delete, sender=ExamTag)
def exam_tag_delete(sender, instance, **kwargs):
    if instance.is_public:
        queue_exams_snapshot_rebuild()


@receiver(post_save, sender=ExamCategory)
@receiver(pre_delete, sender=ExamCategory)
def exam_category_changed(sender, instance, **kwargs):
    # SET_NULL on delete does not fire post_save on the affected exams.
    if kwargs.get('created') or (kwargs.get('update_fields') and 'name' not in kwargs['update_fields']):
        return
    if ExamTag.objects.filter(category_id=instance.pk, is_public=True).exists():
        queue_exams_snapshot_rebuild()


@receiver(post_save, sender=License)
def license_update(sender, instance, **kwargs):
    cache.delete(make_template_fragment_key('license_html', (instance.id,)))


@receiver(post_save, sender=Language)
def language_update(sender, instance, **kwargs):
    cache.delete_many([make_template_fragment_key('language_html', (instance.id,)),
                       'lang:cn_map'])


@receiver(post_save, sender=Judge)
def judge_update(sender, instance, **kwargs):
    cache.delete(make_template_fragment_key('judge_html', (instance.id,)))


@receiver(post_save, sender=Comment)
def comment_update(sender, instance, created, **kwargs):
    cache.delete('comment_feed:%d' % instance.id)
    if not created:
        return
    on_new_comment.delay(instance.id)


@receiver(post_save, sender=BlogPost)
def post_update(sender, instance, **kwargs):
    cache.delete_many([
        make_template_fragment_key('post_summary', (instance.id,)),
        'blog_slug:%d' % instance.id,
        'blog_feed:%d' % instance.id,
    ])
    cache.delete_many([make_template_fragment_key('post_content', (instance.id, engine))
                       for engine in EFFECTIVE_MATH_ENGINES])


@receiver(post_save, sender=Submission)
def submission_count_on_save(sender, instance, created, raw, using, **kwargs):
    if raw:
        transaction.on_commit(partial(refresh_submission_counts, [instance.problem_id], using=using), using=using)
    elif created and not instance.offline_hidden:
        listed_user = Profile.objects.using(using).filter(pk=instance.user_id, is_unlisted=False)
        Problem.objects.using(using).filter(Exists(listed_user), pk=instance.problem_id).update(
            submission_count=F('submission_count') + 1,
        )


@receiver(post_delete, sender=Submission)
def submission_delete(sender, instance, **kwargs):
    finished_submission(instance)
    instance.user._updating_stats_only = True
    instance.user.calculate_points()
    instance.problem._updating_stats_only = True
    instance.problem.update_stats()
    using = kwargs['using']
    transaction.on_commit(partial(refresh_submission_counts, [instance.problem_id], using=using), using=using)
    if _exam_tag_ids_for_problem(instance.problem_id):
        sync_exam_progress_for_user_problem.delay(instance.user_id, instance.problem_id)


@receiver(post_delete, sender=ContestSubmission)
def contest_submission_delete(sender, instance, **kwargs):
    participation = instance.participation
    mark_export(participation.contest_id, f's:{instance.submission_id}')
    participation.recompute_results()
    Submission.objects.filter(id=instance.submission_id).update(contest_object=None)
    from judge.utils.conservative import invalidate
    transaction.on_commit(lambda: invalidate(participation.contest_id))


@receiver(post_save, sender=Organization)
def organization_update(sender, instance, **kwargs):
    keys = [make_template_fragment_key('organization_html', (instance.id, engine))
            for engine in EFFECTIVE_MATH_ENGINES]
    if getattr(instance, '_organization_slug_changed', False):
        transaction.on_commit(lambda: cache.delete_many(keys))
    else:
        cache.delete_many(keys)


def check_organization_member_capacity(instance, reverse, pk_set, using, *, admin_relation=False):
    # RelatedManager.add() sends pre_add within its transaction. Lock organizations
    # in a stable order so every membership entry point shares the same capacity check.
    org_side = not reverse if admin_relation else reverse
    org_ids = {instance.pk} if org_side else pk_set
    for org in Organization.objects.using(using).select_for_update().filter(pk__in=org_ids).order_by('pk'):
        candidates = pk_set if org_side else {instance.pk}
        existing = set(org.members.using(using).filter(pk__in=candidates).values_list('pk', flat=True))
        new_count = len(candidates - existing)
        limit = org.get_member_limit()
        if new_count and limit is not None and org.members.using(using).count() + new_count > limit:
            raise PermissionDenied(
                _('Organization "%(name)s" has reached its member limit (%(limit)d).') % {
                    'name': org.name, 'limit': limit,
                },
            )


@receiver(m2m_changed, sender=Organization.admins.through)
def organization_admin_update(sender, instance, action, reverse, pk_set, using, **kwargs):
    if action == 'pre_add':
        check_organization_member_capacity(instance, reverse, pk_set or set(), using, admin_relation=True)
    elif action == 'post_add':
        if reverse:
            instance.organizations.add(*Organization.objects.using(using).filter(pk__in=pk_set))
        else:
            instance.members.add(*Profile.objects.using(using).filter(pk__in=pk_set))


@receiver(post_save, sender=MiscConfig)
def misc_config_update(sender, instance, **kwargs):
    cache.delete('misc_config')


@receiver(post_delete, sender=MiscConfig)
def misc_config_delete(sender, instance, **kwargs):
    cache.delete('misc_config')


@receiver(post_save, sender=NavigationBar)
@receiver(post_delete, sender=NavigationBar)
def navigation_bar_changed(sender, instance, using, **kwargs):
    transaction.on_commit(lambda: cache.delete(NAVIGATION_BAR_CACHE_KEY), using=using)


@receiver(post_save, sender=ContestSubmission)
def contest_submission_update(sender, instance, **kwargs):
    Submission.objects.filter(id=instance.submission_id).update(contest_object_id=instance.participation.contest_id)
    mark_export(instance.participation.contest_id, f's:{instance.submission_id}')


@receiver(post_save, sender='judge.ContestParticipation')
@receiver(pre_delete, sender='judge.ContestParticipation')
def contest_export_participation(sender, instance, **kwargs):
    mark_export(instance.contest_id, f'p:{instance.pk}')


@receiver(post_save, sender='judge.ContestProblem')
@receiver(post_delete, sender='judge.ContestProblem')
def conservative_contest_problem_changed(sender, instance, **kwargs):
    mark_export(instance.contest_id)
    parent = instance._state.fields_cache.get('contest')
    if parent is not None:
        parent.__dict__.pop('has_public_problem', None)
    from judge.tasks.conservative import rebuild_active_conservative
    from judge.utils.conservative import invalidate
    if Contest.objects.filter(pk=instance.contest_id, conservative_state__in=('BUILDING', 'ON')).exists():
        transaction.on_commit(lambda: invalidate(instance.contest_id, force=True))
        transaction.on_commit(lambda: rebuild_active_conservative.delay(instance.contest_id))


@receiver(post_save, sender=FlatPage)
def flatpage_update(sender, instance, **kwargs):
    cache.delete(make_template_fragment_key('flatpage', (instance.url, )))


@receiver(m2m_changed, sender=Profile.organizations.through)
def profile_organization_update(sender, instance, action, reverse, **kwargs):
    if action == 'pre_add':
        check_organization_member_capacity(instance, reverse, kwargs.get('pk_set') or set(), kwargs['using'])
        return
    orgs_to_be_updated = Organization.objects.none()
    if action == 'pre_clear':
        if reverse:
            instance._organization_ids_before_clear = {instance.pk}
        else:
            instance._organization_ids_before_clear = set(
                instance.organizations.values_list('pk', flat=True),
            )
        return

    if action in ('post_add', 'post_remove'):
        if reverse:
            orgs_to_be_updated = Organization.objects.filter(pk=instance.pk)
        else:
            pks = kwargs.get('pk_set') or set()
            orgs_to_be_updated = Organization.objects.filter(pk__in=pks)
    elif action == 'post_clear':
        org_ids = getattr(instance, '_organization_ids_before_clear', set())
        orgs_to_be_updated = Organization.objects.filter(pk__in=org_ids)
        if hasattr(instance, '_organization_ids_before_clear'):
            delattr(instance, '_organization_ids_before_clear')

    for org in orgs_to_be_updated:
        org.on_user_changes()


@receiver(m2m_changed, sender=Problem.exam_tags.through)
def problem_exam_tags_update(sender, instance, action, reverse, pk_set, **kwargs):
    if action == 'pre_clear':
        if reverse:
            instance._exam_progress_problem_ids_before_clear = set(
                instance.problems.values_list('id', flat=True),
            )
        else:
            instance._exam_progress_exam_tag_ids_before_clear = set(
                instance.exam_tags.values_list('id', flat=True),
            )
        return

    if action not in ('post_add', 'post_remove', 'post_clear'):
        return
    if action == 'post_add' and not pk_set:
        return

    exam_tag_ids = set()

    if action == 'post_add':
        if reverse:
            problem_points = dict(Problem.objects.filter(id__in=pk_set).values_list('id', 'points'))
            rows = [
                ExamTagProblemPoint(
                    exam_tag_id=instance.id,
                    problem_id=problem_id,
                    points=float(problem_points.get(problem_id, 0) or 0),
                )
                for problem_id in pk_set
            ]
            exam_tag_ids.add(instance.id)
        else:
            default_points = float(instance.points or 0)
            rows = [
                ExamTagProblemPoint(
                    exam_tag_id=exam_tag_id,
                    problem_id=instance.id,
                    points=default_points,
                )
                for exam_tag_id in pk_set
            ]
            exam_tag_ids |= set(pk_set)
        if rows:
            ExamTagProblemPoint.objects.bulk_create(rows, ignore_conflicts=True)

    elif action == 'post_remove':
        if reverse:
            ExamTagProblemPoint.objects.filter(exam_tag_id=instance.id, problem_id__in=pk_set).delete()
            exam_tag_ids.add(instance.id)
        else:
            ExamTagProblemPoint.objects.filter(problem_id=instance.id, exam_tag_id__in=pk_set).delete()
            exam_tag_ids |= set(pk_set)

    else:  # post_clear
        if reverse:
            ExamTagProblemPoint.objects.filter(exam_tag_id=instance.id).delete()
            exam_tag_ids.add(instance.id)
            instance._exam_progress_problem_ids_before_clear = set()
        else:
            exam_tag_ids = set(getattr(instance, '_exam_progress_exam_tag_ids_before_clear', set()))
            ExamTagProblemPoint.objects.filter(problem_id=instance.id).delete()
            instance._exam_progress_exam_tag_ids_before_clear = set()

    queue_exams_snapshot_rebuild()
    for exam_tag_id in exam_tag_ids:
        queue_exam_progress_rebuild(exam_tag_id)


@receiver(pre_save, sender=ExamTagProblemPoint)
def exam_tag_problem_point_pre_save(sender, instance, **kwargs):
    if not instance.pk:
        return
    old_pair = (
        ExamTagProblemPoint.objects
        .filter(pk=instance.pk)
        .values_list('exam_tag_id', 'problem_id')
        .first()
    )
    instance._old_exam_tag_problem_pair = old_pair


@receiver(post_save, sender=ExamTagProblemPoint)
def exam_tag_problem_point_update(sender, instance, **kwargs):
    through_model = Problem.exam_tags.through
    old_pair = getattr(instance, '_old_exam_tag_problem_pair', None)
    if old_pair and old_pair != (instance.exam_tag_id, instance.problem_id):
        through_model.objects.filter(examtag_id=old_pair[0], problem_id=old_pair[1]).delete()

    through_model.objects.get_or_create(examtag_id=instance.exam_tag_id, problem_id=instance.problem_id)
    queue_exams_snapshot_rebuild()
    queue_exam_progress_rebuild(instance.exam_tag_id)


@receiver(post_delete, sender=ExamTagProblemPoint)
def exam_tag_problem_point_delete(sender, instance, **kwargs):
    Problem.exam_tags.through.objects.filter(
        examtag_id=instance.exam_tag_id,
        problem_id=instance.problem_id,
    ).delete()
    queue_exams_snapshot_rebuild()
    queue_exam_progress_rebuild(instance.exam_tag_id)


@receiver(post_save, sender=ContestAnnouncement)
def contest_announcement_create(sender, instance, created, **kwargs):
    if not created:
        return

    instance.send()


@receiver(user_registered, sender=RegistrationView)
def registration_user_registered(sender, user, request, **kwargs):
    """Automatically activate user if SEND_ACTIVATION_EMAIL is False"""

    if not getattr(settings, 'SEND_ACTIVATION_EMAIL', True):
        # get should never fail here
        # but if it does, we won't catch it so it can show up in our log
        profile = RegistrationProfile.objects.get(user=user)

        user.is_active = True
        profile.activated = True

        with transaction.atomic():
            user.save()
            profile.save()


@receiver(post_save, sender=ExamScoreMilestone)
@receiver(post_delete, sender=ExamScoreMilestone)
def exam_score_milestone_update(sender, instance, **kwargs):
    queue_exams_snapshot_rebuild()
