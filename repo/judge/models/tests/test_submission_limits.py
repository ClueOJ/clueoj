from unittest.mock import patch

from django import forms
from django.contrib import admin
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import DataError, IntegrityError, transaction
from django.http import HttpResponse
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from judge.admin.contest import ContestAdmin
from judge.models import Contest, ContestParticipation, Judge, Language, Profile, Submission, SubmissionSource
from judge.models.tests.util import (CommonDataMixin, create_contest, create_contest_participation,
                                     create_contest_problem, create_organization, create_problem, create_user)
from judge.utils.submission_limits import submission_queue_full
from judge.views.contests import ContestClone
from judge.views.problem import ProblemSubmit


@override_settings(DMOJ_SUBMISSION_LIMIT=2, STORAGE_CATALOG_SYNC_ENABLED=False, STREAKS_ENABLED=False)
class SubmissionLimitTests(CommonDataMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.profile = cls.users['normal'].profile
        cls.staff = create_user(username='pending-limits-admin', is_staff=True)
        cls.staff.user_permissions.set(Permission.objects.all())
        cls.language, _ = Language.objects.get_or_create(key='CPP20', defaults={
            'name': 'C++20', 'common_name': 'C++', 'ace': 'c_cpp', 'pygments': 'cpp', 'extension': 'cpp',
        })
        cls.problem = create_problem(code='pending_limit', is_public=True, allowed_languages=('CPP20',))
        cls.outside = create_problem(code='pending_outside', is_public=True, allowed_languages=('CPP20',))
        judge = Judge.objects.create(name='pending-limit-judge', auth_key='test-key', online=True)
        judge.runtimes.add(cls.language)
        judge.problems.add(cls.problem, cls.outside)
        cls.contest = create_contest(key='pending_limit', is_visible=True, authors=('superuser',),
                                     max_pending_submissions=3)
        cls.cp = create_contest_problem(contest=cls.contest, problem=cls.problem)

    def pending(self, **kwargs):
        values = dict(user=self.profile, problem=self.problem, language=self.language)
        values.update(kwargs)
        return Submission.objects.create(**values)

    @staticmethod
    def form_data(form):
        data = {}
        for field in form:
            value = field.value()
            if isinstance(field.field, forms.SplitDateTimeField):
                for index, part in enumerate(field.field.widget.decompress(value)):
                    data['%s_%s' % (field.html_name, index)] = part if part is not None else ''
            elif isinstance(field.field, (forms.MultipleChoiceField, forms.ModelMultipleChoiceField)):
                data[field.html_name] = value if value is not None else []
            else:
                data[field.html_name] = value if value is not None else ''
        return data

    def post_form_page(self, url, changes, *, admin_page=False):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        if admin_page:
            form = response.context['adminform'].form
            formsets = [inline.formset for inline in response.context['inline_admin_formsets']]
        else:
            form = response.context['form']
            formsets = [response.context['contest_problem_formset']]
        data = self.form_data(form)
        for formset in formsets:
            data.update(self.form_data(formset.management_form))
            for inline_form in formset.forms:
                data.update(self.form_data(inline_form))
        data.update(changes)
        return self.client.post(url, data)

    def join(self, virtual=ContestParticipation.LIVE):
        participation = create_contest_participation(contest=self.contest, user=self.profile, virtual=virtual)
        Profile.objects.filter(pk=self.profile.pk).update(current_contest=participation)
        return participation

    def submit(self, problem=None, old_submission=None):
        problem = problem or self.problem
        request = RequestFactory().post('/problem/%s/submit' % problem.code, {
            'language': self.language.pk, 'source': 'int main() {}',
        })
        request.user = self.users['normal']
        request.profile = Profile.objects.get(pk=self.profile.pk)
        request.LANGUAGE_CODE = 'en'
        request.in_contest = request.profile.current_contest_id is not None
        kwargs = {'problem': problem.code}
        if old_submission is not None:
            kwargs['submission'] = old_submission.pk
        with patch('judge.models.submission.Submission.judge'):
            return ProblemSubmit.as_view()(request, **kwargs)

    def test_model_accepts_null_and_positive_integers(self):
        for value in (None, 1, 99, 999):
            with self.subTest(value=value):
                self.contest.max_pending_submissions = value
                self.contest.full_clean()
                self.contest.save()
                self.contest.refresh_from_db()
                self.assertEqual(self.contest.max_pending_submissions, value)

    def test_model_rejects_zero_negative_and_invalid_numbers(self):
        for value in (0, -1, '1.5', 'abc'):
            with self.subTest(value=value), self.assertRaises(ValidationError) as error:
                self.contest.max_pending_submissions = value
                self.contest.full_clean()
            self.assertIn('max_pending_submissions', error.exception.message_dict)

    def test_database_rejects_zero_and_negative_even_without_model_validation(self):
        for value in (0, -1):
            with self.subTest(value=value), self.assertRaises((DataError, IntegrityError)), transaction.atomic():
                Contest.objects.filter(pk=self.contest.pk).update(max_pending_submissions=value)

    def test_superuser_admin_form_validates_and_saves_limit(self):
        request = RequestFactory().get('/')
        request.user = self.users['superuser']
        request.profile = request.user.profile
        admin_form = ContestAdmin(Contest, admin.site).get_form(request, obj=self.contest)
        for raw, expected in (('', None), ('1', 1), ('99', 99), ('999', 999)):
            with self.subTest(raw=raw):
                data = self.form_data(admin_form(instance=self.contest))
                data['max_pending_submissions'] = raw
                form = admin_form(data=data, instance=Contest.objects.get(pk=self.contest.pk))
                self.assertTrue(form.is_valid(), form.errors)
                self.assertEqual(form.save().max_pending_submissions, expected)
                # Each subsequent POST starts from the current read-only format_config.
                self.contest.refresh_from_db()
        for raw in ('0', '-1', '1.5', 'abc'):
            with self.subTest(raw=raw):
                data = self.form_data(admin_form(instance=self.contest))
                data['max_pending_submissions'] = raw
                form = admin_form(data=data, instance=Contest.objects.get(pk=self.contest.pk))
                self.assertFalse(form.is_valid())
                self.assertIn('max_pending_submissions', form.errors)

    def test_staff_admin_form_ignores_limit_on_creation(self):
        request = RequestFactory().get('/')
        request.user = self.staff
        request.profile = self.staff.profile
        admin_form = ContestAdmin(Contest, admin.site).get_form(request)
        data = self.form_data(admin_form(instance=self.contest))
        data.update(key='pending_staff_new', max_pending_submissions='999')
        form = admin_form(data=data)
        self.assertNotIn('max_pending_submissions', form.fields)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.save().max_pending_submissions)

    def test_default_contest_inherits_current_site_setting(self):
        self.contest.max_pending_submissions = None
        self.pending()
        with override_settings(DMOJ_SUBMISSION_LIMIT=1):
            self.assertTrue(submission_queue_full(self.profile, contest=self.contest))
        with override_settings(DMOJ_SUBMISSION_LIMIT=3):
            self.assertFalse(submission_queue_full(self.profile, contest=self.contest))
        default = create_contest(key='pending_default')
        self.assertIsNone(default.max_pending_submissions)

    def test_queue_counts_all_users_own_unfinished_submissions(self):
        other_contest = create_contest(key='pending_other')
        self.pending(problem=self.outside, contest_object=other_contest, status='G')
        self.pending(status='P', offline_hidden=True)
        self.assertTrue(submission_queue_full(self.profile))
        self.assertFalse(submission_queue_full(self.profile, contest=self.contest))
        self.pending(status='QU')
        self.assertTrue(submission_queue_full(self.profile, contest=self.contest))

    @override_settings(DMOJ_SUBMISSION_LIMIT=1)
    def test_terminal_submissions_rejudges_and_other_users_do_not_consume_slot(self):
        for status in ('D', 'IE', 'CE', 'AB'):
            self.pending(status=status)
        for status in ('QU', 'P', 'G'):
            self.pending(status=status, rejudged_date=timezone.now())
        self.pending(user=self.users['staff_problem_edit_own'].profile)
        self.assertFalse(submission_queue_full(self.profile))
        pending = self.pending()
        for status in ('QU', 'P', 'G'):
            Submission.objects.filter(pk=pending.pk).update(status=status)
            self.assertTrue(submission_queue_full(self.profile))

    def test_permission_bypasses_site_and_contest_limits(self):
        self.users['normal'].user_permissions.add(Permission.objects.get(codename='spam_submission'))
        self.pending()
        self.pending()
        self.contest.max_pending_submissions = 1
        profile = Profile.objects.get(pk=self.profile.pk)
        self.assertFalse(submission_queue_full(profile))
        self.assertFalse(submission_queue_full(profile, contest=self.contest))

    def test_contest_submit_accepts_third_submission_then_rejects_fourth(self):
        participation = self.join()
        self.pending()
        self.pending()
        self.assertEqual(self.submit().status_code, 302)
        accepted = Submission.objects.latest('pk')
        self.assertEqual(accepted.contest_object_id, self.contest.pk)
        self.assertEqual(accepted.contest.participation_id, participation.pk)
        self.assertEqual(self.submit().status_code, 429)
        self.assertEqual(Submission.objects.count(), 3)

    def test_resubmit_uses_contest_limit(self):
        self.join()
        old = self.pending(status='D')
        SubmissionSource.objects.create(submission=old, source='int main() {}')
        self.pending()
        self.pending()
        self.assertEqual(self.submit(old_submission=old).status_code, 302)
        self.assertEqual(self.submit(old_submission=old).status_code, 429)

    def test_outside_submission_does_not_inherit_joined_contest_limit(self):
        self.join()
        self.pending(contest_object=self.contest)
        self.pending(contest_object=self.contest)
        self.assertEqual(self.submit(problem=self.outside).status_code, 429)
        self.assertEqual(Submission.objects.count(), 2)

    def test_submit_without_contest_uses_site_limit(self):
        self.pending()
        self.assertEqual(self.submit().status_code, 302)
        self.assertIsNone(Submission.objects.latest('pk').contest_object_id)
        self.assertEqual(self.submit().status_code, 429)

    def test_live_virtual_and_spectate_use_same_contest_limit(self):
        self.contest.max_pending_submissions = 1
        self.contest.save()
        participation = self.join()
        for virtual in (ContestParticipation.LIVE, 1, ContestParticipation.SPECTATE):
            with self.subTest(virtual=virtual):
                participation.virtual = virtual
                participation.save()
                self.assertEqual(self.submit().status_code, 302)
                self.assertEqual(self.submit().status_code, 429)
                self.assertEqual(Submission.objects.latest('pk').contest.participation_id, participation.pk)
                Submission.objects.update(status='D')

    def test_lowering_limit_only_blocks_new_admissions_until_slots_free(self):
        self.join()
        first, second = self.pending(), self.pending()
        Contest.objects.filter(pk=self.contest.pk).update(max_pending_submissions=1)
        self.assertEqual(self.submit().status_code, 429)
        self.assertEqual(list(Submission.objects.values_list('status', flat=True)), ['QU', 'QU'])
        Submission.objects.filter(pk=first.pk).update(status='D')
        self.assertEqual(self.submit().status_code, 429)
        Submission.objects.filter(pk=second.pk).update(status='D')
        self.assertEqual(self.submit().status_code, 302)

    def test_total_problem_submission_limit_still_applies(self):
        participation = self.join()
        self.cp.max_submissions = 1
        self.cp.save()
        self.assertEqual(self.submit().status_code, 302)
        with patch('judge.views.problem.generic_message', return_value=HttpResponse('limit')) as message:
            self.submit()
        self.assertIn('exceeded the submission limit', message.call_args.args[2])
        self.assertEqual(participation.submissions.count(), 1)

    def test_clone_preserves_positive_or_inherited_limit(self):
        for value, key in ((99, 'pending_clone99'), (None, 'pending_clonenull')):
            with self.subTest(value=value):
                Contest.objects.filter(pk=self.contest.pk).update(max_pending_submissions=value)
                request = RequestFactory().post('/', {'key': key})
                request.user = self.users['superuser']
                request.profile = request.user.profile
                response = ContestClone.as_view()(request, contest=self.contest.key)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(Contest.objects.get(key=key).max_pending_submissions, value)

    def test_only_superuser_admin_renders_editable_limit(self):
        self.client.force_login(self.users['superuser'])
        for url in (reverse('admin:judge_contest_change', args=[self.contest.pk]),
                    reverse('admin:judge_contest_add')):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'name="max_pending_submissions"')
                self.assertContains(response, 'min="1"')

    def test_admin_cannot_create_long_contest_in_a_free_organization(self):
        organization = create_organization(name='Free Admin Org', slug='free-admin-org')
        self.client.force_login(self.users['superuser'])
        url = reverse('admin:judge_contest_add')
        response = self.post_form_page(url, {
            'key': 'freeadminorg_contest', 'name': 'Organization contest', 'organizations': [organization.pk],
            'is_organization_private': 'on', 'start_time_0': '2027-01-01', 'start_time_1': '00:00:00',
            'end_time_0': '2027-01-08', 'end_time_1': '00:00:01', '_save': 'Save',
        }, admin_page=True)
        self.assertEqual(response.status_code, 200)
        form = response.context['adminform'].form
        self.assertTrue(form.has_error('end_time', 'free_organization_contest_duration_too_long'), form.errors)
        self.assertFalse(Contest.objects.filter(key='freeadminorg_contest').exists())

    def test_admin_cannot_extend_free_organization_contest_past_the_limit(self):
        organization = create_organization(name='Free Admin Org', slug='free-admin-org')
        self.contest.organizations.add(organization)
        duration = timezone.timedelta(days=7)
        self.contest.end_time = self.contest.start_time + duration
        self.contest.save(update_fields=['end_time'])

        self.client.force_login(self.users['superuser'])
        url = reverse('admin:judge_contest_change', args=(self.contest.pk,))
        response = self.post_form_page(url, {
            'start_time_0': '2027-01-01', 'start_time_1': '00:00:00',
            'end_time_0': '2027-01-08', 'end_time_1': '00:00:01', '_save': 'Save',
        }, admin_page=True)
        self.assertEqual(response.status_code, 200)
        form = response.context['adminform'].form
        self.assertTrue(form.has_error('end_time', 'free_organization_contest_duration_too_long'), form.errors)
        self.contest.refresh_from_db()
        self.assertEqual(self.contest.contest_window_length, duration)

    def test_staff_admin_renders_readonly_limit_even_with_all_permissions(self):
        self.assertFalse(self.staff.is_superuser)
        self.assertTrue(self.staff.has_perm('judge.edit_all_contest'))
        self.client.force_login(self.staff)
        for url in (reverse('admin:judge_contest_change', args=[self.contest.pk]),
                    reverse('admin:judge_contest_add')):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'field-max_pending_submissions')
                self.assertNotContains(response, 'name="max_pending_submissions"')
                self.assertIn('max_pending_submissions', response.context['adminform'].readonly_fields)

    def test_staff_admin_post_cannot_change_limit(self):
        self.client.force_login(self.staff)
        response = self.post_form_page(
            reverse('admin:judge_contest_change', args=[self.contest.pk]),
            {'max_pending_submissions': '999', 'name': 'Updated by staff', '_save': 'Save'}, admin_page=True,
        )
        self.assertEqual(response.status_code, 302)
        self.contest.refresh_from_db()
        self.assertEqual(self.contest.name, 'Updated by staff')
        self.assertEqual(self.contest.max_pending_submissions, 3)

    def test_site_forms_hide_limit_for_every_user(self):
        for user in (self.users['superuser'], self.staff):
            self.client.force_login(user)
            for url in (reverse('contest_edit', args=[self.contest.key]), reverse('contest_new')):
                with self.subTest(user=user.username, url=url):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 200)
                    self.assertNotContains(response, 'max_pending_submissions')
                    self.assertNotIn('max_pending_submissions', response.context['form'].fields)

    def test_site_posts_cannot_set_limit_on_create_or_edit(self):
        for index, user in enumerate((self.users['superuser'], self.staff)):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                response = self.post_form_page(reverse('contest_edit', args=[self.contest.key]), {
                    'max_pending_submissions': '999', 'name': 'Updated on site %s' % index,
                })
                self.assertEqual(response.status_code, 302)
                self.contest.refresh_from_db()
                self.assertEqual(self.contest.name, 'Updated on site %s' % index)
                self.assertEqual(self.contest.max_pending_submissions, 3)
                key = 'pending_site_new%s' % index
                response = self.post_form_page(reverse('contest_new'), {
                    'key': key, 'name': key, 'max_pending_submissions': '999',
                    'start_time': self.contest.start_time.isoformat(),
                    'end_time': self.contest.end_time.isoformat(),
                })
                errors = None
                if response.status_code == 200:
                    formset = response.context['contest_problem_formset']
                    errors = (response.context['form'].errors, formset.errors, formset.non_form_errors())
                self.assertEqual(response.status_code, 302, errors)
                self.assertIsNone(Contest.objects.get(key=key).max_pending_submissions)
