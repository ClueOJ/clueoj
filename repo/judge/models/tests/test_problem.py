from datetime import date
import io
import zipfile

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.exceptions import ValidationError
from django.db import transaction
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from judge.forms import ProblemEditForm
from judge.models import ContestParticipation, ExternalProblem, Language, LanguageLimit, Organization, Problem, ProblemData, \
    ProblemTestCase as ProblemTestCaseModel, Submission
from judge.models.problem import ProblemTestcaseAccess, disallowed_characters_validator
from judge.models.tests.util import CommonDataMixin, create_contest, create_contest_participation, \
    create_contest_problem, create_organization, create_problem, create_problem_type, create_solution, \
    create_user
from judge.views.problem_data import ProblemMirrorForm
from judge.utils.problem_mirror import get_mirrorable_source_queryset, test_data_source, validate_mirror_source_for_target


class ProblemTestCase(CommonDataMixin, TestCase):
    @classmethod
    def setUpTestData(self):
        super().setUpTestData()
        _now = timezone.now()

        self.users.update({
            'staff_problem_edit_only_all': create_user(
                username='staff_problem_edit_only_all',
                is_staff=True,
                user_permissions=('edit_all_problem',),
            ),
            'normal_in_contest': create_user(
                username='normal_in_contest',
            ),
        })

        self.users.update({
            'suggester': create_user(
                username='suggester',
                user_permissions=('edit_own_problem', 'suggest_new_problem', 'rejudge_submission'),
            ),
        })

        create_problem_type(name='type')

        self.basic_problem = create_problem(
            code='basic',
            allowed_languages=Language.objects.values_list('key', flat=True),
            types=('type',),
            authors=('normal',),
            testers=('staff_problem_edit_public',),
        )

        self.testcase_allow_all = create_problem(
            code='allow_all',
            allowed_languages=Language.objects.values_list('key', flat=True),
            types=('type',),
            authors=('superuser',),
            is_public=True,
            testcase_visibility_mode=ProblemTestcaseAccess.ALWAYS,
        )

        self.testcase_allow_out_contest = create_problem(
            code='allow_out_contest',
            allowed_languages=Language.objects.values_list('key', flat=True),
            types=('type',),
            authors=('superuser',),
            is_public=True,
            testcase_visibility_mode=ProblemTestcaseAccess.OUT_CONTEST,
        )

        self.basic_contest = create_contest(
            key='basic',
            start_time=_now - timezone.timedelta(days=1),
            end_time=_now + timezone.timedelta(days=100),
            authors=('superuser', ),
        )

        create_contest_problem(
            problem=self.testcase_allow_out_contest,
            contest=self.basic_contest,
        )

        for user in (
            'normal_in_contest', 'superuser', 'staff_problem_edit_own',
                'staff_problem_see_all', 'staff_problem_edit_all'):
            self.users[user].profile.current_contest = create_contest_participation(
                contest='basic',
                user=user,
                real_start=_now - timezone.timedelta(hours=1),
                virtual=ContestParticipation.LIVE,
            )
            self.users[user].profile.save()

        limits = []
        for lang in Language.objects.filter(common_name=Language.get_python3().common_name):
            limits.append(
                LanguageLimit(
                    problem=self.basic_problem,
                    language=lang,
                    time_limit=100,
                    memory_limit=131072,
                ),
            )
        LanguageLimit.objects.bulk_create(limits)

        self.organization_private_problem = create_problem(
            code='organization_private',
            time_limit=2,
            is_public=True,
            is_organization_private=True,
            curators=('staff_problem_edit_own', 'staff_problem_edit_own_no_staff'),
        )

        self.problem_organization = create_organization(
            name='problem organization',
            admins=('normal', 'staff_problem_edit_public'),
        )
        self.organization_admin_private_problem = create_problem(
            code='org_admin_private',
            is_organization_private=True,
            organizations=('problem organization',),
        )
        self.organization_admin_problem = create_problem(
            code='organization_admin',
            organizations=('problem organization',),
        )

        self.suggesting_problem = create_problem(
            code='suggesting',
            suggester=self.users['suggester'].profile,
        )

    def setUp(self):
        self.client.defaults['HTTP_HOST'] = 'localhost'

    def test_basic_problem(self):
        self.assertEqual(str(self.basic_problem), self.basic_problem.name)
        self.assertCountEqual(
            self.basic_problem.languages_list(),
            set(Language.objects.values_list('common_name', flat=True)),
        )
        self.basic_problem.user_count = -1000
        self.basic_problem.ac_rate = -1000
        self.basic_problem.update_stats()
        self.assertEqual(self.basic_problem.user_count, 0)
        self.assertEqual(self.basic_problem.ac_rate, 0)

        self.assertListEqual(list(self.basic_problem.author_ids), [self.users['normal'].profile.id])
        self.assertListEqual(list(self.basic_problem.editor_ids), [self.users['normal'].profile.id])
        self.assertListEqual(list(self.basic_problem.tester_ids), [self.users['staff_problem_edit_public'].profile.id])
        self.assertListEqual(list(self.basic_problem.usable_languages), [])
        self.assertListEqual(self.basic_problem.types_list, ['type'])
        self.assertSetEqual(self.basic_problem.usable_common_names, set())

        self.assertEqual(self.basic_problem.translated_name('ABCDEFGHIJK'), self.basic_problem.name)

        self.assertFalse(self.basic_problem.clarifications.exists())

    def test_basic_problem_language_limits(self):
        for common_name, memory_limit in self.basic_problem.language_memory_limit:
            self.assertEqual(memory_limit, 131072)
        for common_name, time_limit in self.basic_problem.language_time_limit:
            self.assertEqual(time_limit, 100)

    def test_submission_count_tracks_attempts_and_profile_listing(self):
        problem = self.basic_problem
        profile = self.users['normal'].profile
        language = Language.get_python3()
        queued = Submission.objects.create(problem=problem, user=profile, language=language)
        failed = Submission.objects.create(problem=problem, user=profile, language=language, status='CE', result='CE')
        Submission.objects.create(problem=problem, user=profile, language=language, offline_hidden=True)

        # The problem instance predates the submissions. Saving it must leave the live count intact.
        problem.save()
        problem.refresh_from_db()
        self.assertEqual(problem.submission_count, 2)

        queued.status, queued.result = 'D', 'WA'
        queued.save(update_fields=['status', 'result'])
        with transaction.atomic():
            Submission.objects.create(problem=problem, user=profile, language=language)
            transaction.set_rollback(True)
        problem.refresh_from_db()
        self.assertEqual(problem.submission_count, 2)

        with self.captureOnCommitCallbacks(execute=True):
            failed.delete()
        problem.refresh_from_db()
        self.assertEqual(problem.submission_count, 1)

        with self.captureOnCommitCallbacks(execute=True):
            profile.is_unlisted = True
            profile.save(update_fields=['is_unlisted'])
        Submission.objects.create(problem=problem, user=profile, language=language)
        problem.refresh_from_db()
        self.assertEqual(problem.submission_count, 0)

        with self.captureOnCommitCallbacks(execute=True):
            profile.is_unlisted = False
            profile.save()
        problem.refresh_from_db()
        self.assertEqual(problem.submission_count, 2)

    def test_basic_problem_methods(self):
        self.assertTrue(self.basic_problem.is_editor(self.users['normal'].profile))

        data = {
            'superuser': {
                'is_accessible_by': self.assertTrue,
                'is_editable_by': self.assertTrue,
            },
            'staff_problem_edit_own': {
                'is_accessible_by': self.assertFalse,
                'is_editable_by': self.assertFalse,
            },
            'staff_problem_see_all': {
                'is_accessible_by': self.assertTrue,
                'is_editable_by': self.assertFalse,
            },
            'staff_problem_edit_all': {
                'is_accessible_by': self.assertTrue,
                'is_editable_by': self.assertTrue,
            },
            'staff_problem_edit_public': {
                'is_accessible_by': self.assertTrue,
                'is_editable_by': self.assertFalse,
            },
            'staff_problem_see_organization': {
                'is_accessible_by': self.assertFalse,
                'is_editable_by': self.assertFalse,
            },
            'normal': {
                'is_accessible_by': self.assertTrue,
                'is_editable_by': self.assertFalse,
            },
            'anonymous': {
                'is_accessible_by': self.assertFalse,
                'is_editable_by': self.assertFalse,
            },
        }
        self._test_object_methods_with_users(self.basic_problem, data)

    def test_testcase_visible(self):
        data_basic = {
            'superuser': {
                'is_testcase_accessible_by': self.assertTrue,
            },
            'staff_problem_edit_own': {
                'is_testcase_accessible_by': self.assertFalse,
            },
            'staff_problem_see_all': {
                'is_testcase_accessible_by': self.assertFalse,
            },
            'staff_problem_edit_all': {
                'is_testcase_accessible_by': self.assertTrue,
            },
            'normal': {
                'is_testcase_accessible_by': self.assertFalse,
            },
            'anonymous': {
                'is_testcase_accessible_by': self.assertFalse,
            },
        }
        self._test_object_methods_with_users(self.basic_problem, data_basic)

        data_all = {
            'superuser': {
                'is_testcase_accessible_by': self.assertTrue,
            },
            'staff_problem_edit_own': {
                'is_testcase_accessible_by': self.assertTrue,
            },
            'staff_problem_see_all': {
                'is_testcase_accessible_by': self.assertTrue,
            },
            'staff_problem_edit_all': {
                'is_testcase_accessible_by': self.assertTrue,
            },
            'normal': {
                'is_testcase_accessible_by': self.assertTrue,
            },
            'anonymous': {
                'is_testcase_accessible_by': self.assertTrue,
            },
        }
        self._test_object_methods_with_users(self.testcase_allow_all, data_all)

        data_out_contest = {
            'superuser': {
                'is_testcase_accessible_by': self.assertTrue,
            },
            'staff_problem_edit_own': {
                'is_testcase_accessible_by': self.assertFalse,
            },
            'staff_problem_see_all': {
                'is_testcase_accessible_by': self.assertFalse,
            },
            'staff_problem_edit_all': {
                'is_testcase_accessible_by': self.assertTrue,
            },
            'normal': {
                'is_testcase_accessible_by': self.assertTrue,
            },
            'normal_in_contest': {
                'is_testcase_accessible_by': self.assertFalse,
            },
            'anonymous': {
                'is_testcase_accessible_by': self.assertFalse,
            },
        }
        self._test_object_methods_with_users(self.testcase_allow_out_contest, data_out_contest)

    def test_organization_private_problem_methods(self):
        self.assertFalse(self.organization_private_problem.is_accessible_by(self.users['normal']))
        self.users['normal'].profile.organizations.add(self.organizations['open'])
        self.assertFalse(self.organization_private_problem.is_accessible_by(self.users['normal']))
        self.organizations['open'].paid_until = date(2100, 1, 1)
        self.organizations['open'].save(update_fields=['paid_until'])
        self.organization_private_problem.organizations.add(self.organizations['open'])

        data = {
            'staff_problem_edit_own': {
                'is_accessible_by': self.assertTrue,
                'is_editable_by': self.assertTrue,
                'is_subs_manageable_by': self.assertTrue,
            },
            'staff_problem_see_all': {
                'is_accessible_by': self.assertTrue,
                'is_editable_by': self.assertFalse,
                'is_subs_manageable_by': self.assertFalse,
            },
            'staff_problem_edit_all': {
                'is_accessible_by': self.assertTrue,
                'is_editable_by': self.assertTrue,
            },
            'staff_problem_edit_public': {
                'is_accessible_by': self.assertTrue,
                'is_editable_by': self.assertTrue,
            },
            'staff_problem_see_organization': {
                'is_accessible_by': self.assertTrue,
                'is_editable_by': self.assertFalse,
            },
            'staff_problem_edit_all_with_rejudge': {
                'is_editable_by': self.assertTrue,
                'is_subs_manageable_by': self.assertTrue,
            },
            'staff_problem_edit_own_no_staff': {
                'is_editable_by': self.assertTrue,
                'is_subs_manageable_by': self.assertFalse,
            },
            'normal': {
                'is_accessible_by': self.assertTrue,
                'is_editable_by': self.assertFalse,
            },
            'anonymous': {
                'is_accessible_by': self.assertFalse,
                'is_editable_by': self.assertFalse,
            },
        }
        self._test_object_methods_with_users(self.organization_private_problem, data)

    def test_organization_admin_private_problem_methods(self):
        data = {
            'staff_problem_edit_own': {
                'is_accessible_by': self.assertFalse,
                'is_editable_by': self.assertFalse,
                'is_subs_manageable_by': self.assertFalse,
            },
            'staff_problem_see_all': {
                'is_accessible_by': self.assertTrue,
                'is_editable_by': self.assertFalse,
                'is_subs_manageable_by': self.assertFalse,
            },
            'staff_problem_edit_all': {
                'is_accessible_by': self.assertTrue,
                'is_editable_by': self.assertTrue,
            },
            'staff_problem_edit_public': {
                'is_accessible_by': self.assertFalse,
                'is_editable_by': self.assertFalse,
            },
            'staff_problem_see_organization': {
                'is_accessible_by': self.assertFalse,
                'is_editable_by': self.assertFalse,
            },
            'staff_organization_admin': {
                'is_accessible_by': self.assertFalse,
                'is_editable_by': self.assertFalse,
            },
            'normal': {
                'is_accessible_by': self.assertFalse,
                'is_editable_by': self.assertFalse,
            },
            'anonymous': {
                'is_accessible_by': self.assertFalse,
                'is_editable_by': self.assertFalse,
            },
        }
        self._test_object_methods_with_users(self.organization_admin_private_problem, data)

    def test_organization_admin_problem_methods(self):
        data = {
            'staff_problem_edit_all': {
                'is_accessible_by': self.assertTrue,
                'is_editable_by': self.assertTrue,
            },
            'staff_problem_edit_public': {
                'is_accessible_by': self.assertFalse,
                'is_editable_by': self.assertFalse,
            },
            'staff_organization_admin': {
                'is_accessible_by': self.assertFalse,
                'is_editable_by': self.assertFalse,
            },
            'normal': {
                'is_accessible_by': self.assertFalse,
                'is_editable_by': self.assertFalse,
            },
            'anonymous': {
                'is_accessible_by': self.assertFalse,
                'is_editable_by': self.assertFalse,
            },
        }
        self._test_object_methods_with_users(self.organization_admin_problem, data)

    def test_suggesting_problem_methods(self):
        data = {
            'superuser': {
                'is_accessible_by': self.assertTrue,
                'is_editable_by': self.assertTrue,
            },
            'staff_problem_edit_own': {
                'is_accessible_by': self.assertFalse,
                'is_editable_by': self.assertFalse,
            },
            'staff_problem_see_all': {
                'is_accessible_by': self.assertTrue,
                'is_editable_by': self.assertFalse,
            },
            'staff_problem_edit_all': {
                'is_accessible_by': self.assertTrue,
                'is_editable_by': self.assertTrue,
            },
            'staff_problem_edit_public': {
                'is_accessible_by': self.assertFalse,
                'is_editable_by': self.assertFalse,
            },
            'staff_organization_admin': {
                'is_accessible_by': self.assertFalse,
                'is_editable_by': self.assertFalse,
            },
            'staff_problem_see_organization': {
                'is_accessible_by': self.assertFalse,
                'is_editable_by': self.assertFalse,
            },
            'normal': {
                'is_accessible_by': self.assertFalse,
                'is_editable_by': self.assertFalse,
            },
            'anonymous': {
                'is_accessible_by': self.assertFalse,
                'is_editable_by': self.assertFalse,
            },
            'suggester': {
                'is_accessible_by': self.assertTrue,
                'is_editable_by': self.assertTrue,
                'is_rejudgeable_by': self.assertTrue,
            },
        }
        self._test_object_methods_with_users(self.suggesting_problem, data)

    def test_problems_list(self):
        for name, user in self.users.items():
            with self.subTest(user=name):
                with self.subTest(list='accessible problems'):
                    # We only care about consistency between Problem.is_accessible_by and Problem.get_visible_problems
                    problem_codes = []
                    for problem in Problem.objects.prefetch_related('authors', 'curators', 'testers', 'organizations'):
                        if problem.is_accessible_by(user):
                            problem_codes.append(problem.code)

                    self.assertCountEqual(
                        Problem.get_visible_problems(user).distinct().values_list('code', flat=True),
                        problem_codes,
                    )

                with self.subTest(list='editable problems'):
                    # We only care about consistency between Problem.is_editable_by and Problem.get_editable_problems
                    problem_codes = []
                    for problem in Problem.objects.prefetch_related('authors', 'curators'):
                        if problem.is_editable_by(user):
                            problem_codes.append(problem.code)

                    self.assertCountEqual(
                        Problem.get_editable_problems(user).distinct().values_list('code', flat=True),
                        problem_codes,
                    )

    def test_mirror_cache_is_direct_and_second_level_is_rejected(self):
        root = create_problem(code='mirror_root_public', is_public=True)
        first = create_problem(code='mirror_first_public', is_public=True, mirror_of=root)
        self.assertEqual(first.mirror_root_id, root.id)
        with self.assertRaises(ValidationError):
            create_problem(code='mirror_second_public', is_public=True, mirror_of=first)

    def test_mirror_cycle_is_rejected(self):
        root = create_problem(code='mirror_cycle_root', is_public=True)
        first = create_problem(code='mirror_cycle_first', is_public=True, mirror_of=root)
        with self.assertRaises(ValidationError):
            root.mirror_of = first
            root.save()

    def test_mirror_permission_policy_allows_globally_public_or_editable_sources(self):
        editor = self.users['staff_problem_edit_own']
        public_source = create_problem(code='mirror_policy_public', is_public=True)
        private_source = create_problem(code='mirror_policy_private', is_public=False,
                                        authors=('staff_problem_edit_own',))
        self.assertFalse(public_source.is_editable_by(editor))
        validate_mirror_source_for_target(editor, public_source)
        validate_mirror_source_for_target(editor, private_source)
        validate_mirror_source_for_target(self.users['superuser'], public_source)

    def test_mirror_source_queryset_allows_globally_public_or_editable_sources(self):
        public_source = create_problem(code='mirror_list_public', is_public=True)
        editable_source = create_problem(code='mirror_list_editable', is_public=False,
                                         authors=('staff_problem_edit_own',))
        ids = set(get_mirrorable_source_queryset(self.users['staff_problem_edit_own']).values_list('pk', flat=True))
        self.assertIn(editable_source.pk, ids)
        self.assertIn(public_source.pk, ids)
        normal_ids = set(get_mirrorable_source_queryset(self.users['normal']).values_list('pk', flat=True))
        self.assertIn(public_source.pk, normal_ids)
        self.assertNotIn(editable_source.pk, normal_ids)

    def test_mirror_source_queryset_excludes_active_external_problems(self):
        normal_source = create_problem(code='mirror_list_normal_source', is_public=True, authors=('staff_problem_edit_own',))
        external_source = create_problem(code='mirror_list_external_source', is_public=True, authors=('staff_problem_edit_own',))
        inactive_external_source = create_problem(code='mirror_list_inactive_external', is_public=True, authors=('staff_problem_edit_own',))
        ExternalProblem.objects.create(
            problem=external_source,
            config=None,
            oj='vjudge',
            external_problem_id='external-active',
            is_active=True,
        )
        ExternalProblem.objects.create(
            problem=inactive_external_source,
            config=None,
            oj='vjudge',
            external_problem_id='external-inactive',
            is_active=False,
        )

        queryset_ids = set(get_mirrorable_source_queryset(
            self.users['staff_problem_edit_own'],
        ).values_list('id', flat=True))

        self.assertIn(normal_source.id, queryset_ids)
        self.assertIn(inactive_external_source.id, queryset_ids)
        self.assertNotIn(external_source.id, queryset_ids)
        with self.assertRaises(ValidationError):
            validate_mirror_source_for_target(self.users['normal'], external_source)

    def test_problem_data_mirror_form_does_not_readd_active_external_source(self):
        external_source = create_problem(code='mirror_form_external_source', is_public=True)
        mirror = create_problem(code='mirror_form_external_child', is_public=True, mirror_of=external_source)
        ExternalProblem.objects.create(
            problem=external_source,
            config=None,
            oj='vjudge',
            external_problem_id='external-form',
            is_active=True,
        )

        form = ProblemMirrorForm(instance=mirror, user=self.users['normal'])

        self.assertNotIn(external_source.pk, form.fields['mirror_of'].queryset.values_list('pk', flat=True))

    def test_mirror_uses_updated_root_without_copying_cases(self):
        root = create_problem(code='mirror_custom_root', is_public=True)
        case = ProblemTestCaseModel.objects.create(dataset=root, order=1, type='C', points=10, is_pretest=False)
        mirror = create_problem(code='mirror_custom_child', mirror_of=root)
        self.assertEqual(test_data_source(mirror).pk, root.pk)
        case.points = 7
        case.save(update_fields=['points'])
        self.assertEqual(test_data_source(mirror).cases.get(order=1).points, 7)
        self.assertFalse(mirror.cases.exists())
        self.assertFalse(ProblemData.objects.filter(problem=mirror).exists())

    def test_set_mirror_does_not_override_existing_cases(self):
        root = create_problem(code='mirror_keep_existing_root', is_public=True, types=('type',))
        ProblemTestCaseModel.objects.create(
            dataset=root, order=1, type='C', input_file='1.in', output_file='1.out', points=10, is_pretest=False,
        )

        child = create_problem(code='mirror_keep_existing_child', is_public=True, types=('type',))
        ProblemTestCaseModel.objects.create(
            dataset=child, order=1, type='C', input_file='x.in', output_file='x.out', points=33, is_pretest=False,
        )

        Problem.objects.filter(pk=child.pk).update(is_locked=False)
        child.mirror_of = root
        child.save()

        self.assertEqual(child.cases.count(), 1)
        self.assertEqual(child.cases.get(order=1).points, 33)
        self.assertEqual(child.cases.get(order=1).input_file, 'x.in')

    def test_mirror_get_leaves_legacy_case_mapping_unchanged(self):
        root = create_problem(code='mirror_fix_root', is_public=True)
        mirror = create_problem(code='mirror_fix_child', mirror_of=root, authors=('staff_problem_edit_all',))
        case = ProblemTestCaseModel.objects.create(dataset=mirror, order=1, type='C', input_file='legacy.in',
                                                   output_file='legacy.out', points=77, is_pretest=False)
        self.client.force_login(self.users['staff_problem_edit_all'])
        response = self.client.get(reverse('problem_data', args=[mirror.code]))
        self.assertEqual(response.status_code, 200)
        case.refresh_from_db()
        self.assertEqual((case.input_file, case.output_file, case.points), ('legacy.in', 'legacy.out', 77))
        self.assertFalse(ProblemData.objects.filter(problem=mirror).exists())

    def _problem_edit_payload(self, problem, mirror_of=None):
        Problem.objects.filter(pk=problem.pk).update(is_locked=False)
        payload = {
            'is_public': 'on' if problem.is_public else '',
            'code': problem.code,
            'name': problem.name,
            'time_limit': str(problem.time_limit),
            'memory_limit': str(problem.memory_limit),
            'points': str(problem.points),
            'source': problem.source or '',
            'group': str(problem.group_id),
            'testcase_visibility_mode': problem.testcase_visibility_mode,
            'description': problem.description or '',
            'types': [str(pk) for pk in problem.types.values_list('id', flat=True)],
            'testers': [str(pk) for pk in problem.testers.values_list('id', flat=True)],
            'mirror_of': str(mirror_of.pk) if mirror_of else '',
        }
        if problem.partial:
            payload['partial'] = 'on'
        return payload

    def _problem_data_payload(self, include_zip_clear=True):
        payload = {
            'mirror-test_source': 'local',
            'problem-data-checker': 'standard',
            'problem-data-checker_args': '',
            'problem-data-checker_type': 'default',
            'problem-data-grader': 'standard',
            'problem-data-grader_args': '',
            'problem-data-io_method': 'standard',
            'problem-data-io_input_file': '',
            'problem-data-io_output_file': '',
            'problem-data-output_limit': '',
            'cases-TOTAL_FORMS': '0',
            'cases-INITIAL_FORMS': '0',
            'cases-MIN_NUM_FORMS': '0',
            'cases-MAX_NUM_FORMS': '1',
        }
        if include_zip_clear:
            payload['problem-data-zipfile-clear'] = 'on'
        return payload

    def _valid_local_payload(self):
        payload = self._problem_data_payload(include_zip_clear=False)
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as data:
            data.writestr('1.in', '1\n')
            data.writestr('1.out', '1\n')
        payload.update({
            'problem-data-zipfile': SimpleUploadedFile('own-tests.zip', archive.getvalue()),
            'cases-TOTAL_FORMS': '1', 'cases-0-order': '1', 'cases-0-type': 'C',
            'cases-0-input_file': '1.in', 'cases-0-output_file': '1.out', 'cases-0-points': '10',
        })
        return payload

    def test_problem_edit_form_ignores_mirror_for_non_org_admin(self):
        mirror_source = create_problem(code='mirror_form_public_source', is_public=True)
        org_problem = create_problem(
            code='problemorganization_mfna',
            is_public=True,
            is_organization_private=True,
            organizations=('problem organization',),
            types=('type',),
        )

        payload = self._problem_edit_payload(org_problem, mirror_of=mirror_source)
        form = ProblemEditForm(
            data=payload,
            instance=org_problem,
            user=self.users['staff_problem_edit_own'],
            org_pk=self.problem_organization.pk,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertNotIn('mirror_of', form.fields)
        form.save()
        org_problem.refresh_from_db()
        self.assertIsNone(org_problem.mirror_of_id)

    def test_problem_edit_form_allows_mirror_for_org_admin(self):
        mirror_source = create_problem(code='mirror_form_public_source_admin', is_public=True)
        org_problem = create_problem(
            code='problemorganization_mfa',
            is_public=True,
            is_organization_private=True,
            organizations=('problem organization',),
            types=('type',),
        )

        payload = self._problem_edit_payload(org_problem, mirror_of=mirror_source)
        form = ProblemEditForm(
            data=payload,
            instance=org_problem,
            user=self.users['normal'],
            org_pk=self.problem_organization.pk,
        )
        self.assertTrue(form.is_valid(), form.errors)

    def test_problem_data_warns_before_root_archive_update(self):
        root = create_problem(
            code='mirror_warning_root',
            is_public=True,
            authors=('staff_problem_edit_own',),
            types=('type',),
        )
        ProblemData.objects.get_or_create(problem=root)
        mirror = create_problem(
            code='mirror_warning_child',
            is_public=True,
            types=('type',),
            mirror_of=root,
        )
        mirror.save()

        self.client.force_login(self.users['staff_problem_edit_all'])
        url = reverse('problem_data', args=[root.code])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['mirror_dependents_count'], 1)
        self.assertContains(response, 'Updating this test data affects all mirror problems using it.')
        self.assertNotContains(response, 'confirm_mirror_root_archive_update')

        Problem.objects.filter(pk=root.pk).update(is_locked=False)
        payload = self._valid_local_payload()
        payload['problem-data-checker'] = 'invalid-checker'
        response = self.client.post(url, data=payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['mirror_dependents_count'], 1)
        self.assertContains(response, 'Updating this test data affects all mirror problems using it.')
        self.assertNotContains(response, 'confirm_mirror_root_archive_update')
        root.refresh_from_db()
        self.assertFalse(root.is_locked)

    def test_problem_data_page_shows_mirror_selector(self):
        problem = create_problem(
            code='mirror_selector_page',
            is_public=True,
            authors=('staff_problem_edit_own',),
            types=('type',),
        )
        ProblemData.objects.get_or_create(problem=problem)

        self.client.force_login(self.users['staff_problem_edit_all'])
        response = self.client.get(reverse('problem_data', args=[problem.code]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id_mirror-mirror_of')
        self.assertContains(response, 'name="mirror-mirror_of"')
        self.assertContains(response, 'value=""')

    def test_problem_data_switch_to_local_applies_own_valid_dataset(self):
        root = create_problem(code='mirror_none_root', is_public=True)
        mirror = create_problem(code='mirror_none_child', mirror_of=root, authors=('staff_problem_edit_all',))
        Problem.objects.filter(pk=mirror.pk).update(is_locked=False)
        self.client.force_login(self.users['staff_problem_edit_all'])
        response = self.client.post(reverse('problem_data', args=[mirror.code]), data=self._valid_local_payload())
        self.assertEqual(response.status_code, 302)
        mirror.refresh_from_db()
        data = ProblemData.objects.get(problem=mirror)
        self.assertIsNone(mirror.mirror_of_id)
        self.assertIsNone(mirror.mirror_root_id)
        self.assertTrue(mirror.is_locked)
        self.assertTrue(data.has_yml())
        self.assertEqual(data.archive_source_problem_id, mirror.pk)
        self.assertEqual(mirror.cases.count(), 1)
        self.assertFalse(ProblemData.objects.filter(problem=root).exists())

    def test_problem_data_applies_shared_root_archive_without_confirmation(self):
        root = create_problem(
            code='mirror_warning_confirm_root',
            is_public=True,
            authors=('staff_problem_edit_own',),
            types=('type',),
        )
        ProblemData.objects.get_or_create(problem=root)
        mirror = create_problem(
            code='mirror_warning_confirm_child',
            is_public=True,
            types=('type',),
            mirror_of=root,
        )
        mirror.save()
        ProblemTestCaseModel.objects.create(dataset=root, order=1, type='C', points=3, is_pretest=False)

        Problem.objects.filter(pk=root.pk).update(is_locked=False)
        self.client.force_login(self.users['staff_problem_edit_all'])
        payload = self._valid_local_payload()
        payload['cases-INITIAL_FORMS'] = '1'
        payload['cases-0-id'] = str(root.cases.get().pk)
        response = self.client.post(reverse('problem_data', args=[root.code]), data=payload)
        self.assertEqual(response.status_code, 302)
        root.refresh_from_db()
        mirror.refresh_from_db()
        self.assertTrue(root.is_locked)
        self.assertTrue(root.data_files.has_yml())
        self.assertEqual(test_data_source(mirror).cases.get().points, 10)
        self.assertEqual(mirror.mirror_of_id, root.pk)
        self.assertFalse(mirror.cases.exists())
        self.assertFalse(ProblemData.objects.filter(problem=mirror).exists())

    def test_problem_data_mirror_ignores_hidden_file_configuration(self):
        root = create_problem(code='mirror_post_root', is_public=True)
        mirror = create_problem(code='mirror_post_child', mirror_of=root, authors=('staff_problem_edit_all',))
        Problem.objects.filter(pk=mirror.pk).update(is_locked=False)
        self.client.force_login(self.users['staff_problem_edit_all'])
        response = self.client.post(reverse('problem_data', args=[mirror.code]), data={
            'mirror-test_source': 'mirror', 'mirror-mirror_of': str(root.pk),
            'problem-data-checker': 'invalid-ignored-checker', 'cases-TOTAL_FORMS': 'invalid',
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(ProblemData.objects.filter(problem=mirror).exists())
        self.assertFalse(mirror.cases.exists())

    def test_problem_data_switch_mirror_source_uses_new_root_without_copy(self):
        root_a = create_problem(code='mirror_switch_a', is_public=True)
        root_b = create_problem(code='mirror_switch_b', is_public=True)
        mirror = create_problem(code='mirror_switch_child', mirror_of=root_a, authors=('staff_problem_edit_all',))
        legacy = ProblemTestCaseModel.objects.create(dataset=mirror, order=1, type='C', points=99, is_pretest=False)
        Problem.objects.filter(pk=mirror.pk).update(is_locked=False)
        self.client.force_login(self.users['staff_problem_edit_all'])
        response = self.client.post(reverse('problem_data', args=[mirror.code]), data={
            'mirror-test_source': 'mirror', 'mirror-mirror_of': str(root_b.pk),
        })
        self.assertEqual(response.status_code, 302)
        mirror.refresh_from_db()
        self.assertEqual(mirror.mirror_of_id, root_b.pk)
        self.assertEqual(mirror.mirror_root_id, root_b.pk)
        self.assertEqual(test_data_source(mirror).pk, root_b.pk)
        self.assertTrue(ProblemTestCaseModel.objects.filter(pk=legacy.pk).exists())
        self.assertFalse(ProblemData.objects.filter(problem=mirror).exists())

    def test_problem_data_mirror_get_has_no_local_testcase_form_rows(self):
        root = create_problem(code='mirror_get_root', is_public=True)
        mirror = create_problem(code='mirror_get_child', mirror_of=root, authors=('staff_problem_edit_all',))
        ProblemTestCaseModel.objects.create(dataset=mirror, order=1, type='C', points=1, is_pretest=False)
        self.client.force_login(self.users['staff_problem_edit_all'])
        response = self.client.get(reverse('problem_data', args=[mirror.code]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['cases_formset'].total_form_count(), 0)
        self.assertEqual(mirror.cases.count(), 1)

    def test_mirror_editor_cannot_download_root_data(self):
        root = create_problem(
            code='mirror_download_root',
            is_public=True,
            authors=('staff_problem_edit_own',),
            types=('type',),
        )
        root_data, _ = ProblemData.objects.get_or_create(problem=root)
        zip_bytes = io.BytesIO()
        with zipfile.ZipFile(zip_bytes, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('1.in', '1\n')
            archive.writestr('1.out', '1\n')
        root_data.zipfile.save('mirror_download_root.zip', ContentFile(zip_bytes.getvalue()), save=True)

        mirror = create_problem(
            code='mirror_download_child',
            is_public=True,
            authors=('staff_problem_edit_own_no_staff',),
            mirror_of=root,
            types=('type',),
        )
        mirror.refresh_from_db()

        self.client.force_login(self.users['staff_problem_edit_own_no_staff'])
        file_response = self.client.get(reverse('problem_data_file', args=[mirror.code, 'mirror_download_root.zip']))
        self.assertEqual(file_response.status_code, 404)

    def test_root_owner_can_download_mirror_data(self):
        root = create_problem(
            code='mirror_download_root_owner',
            is_public=True,
            authors=('staff_problem_edit_own',),
            types=('type',),
        )
        root_data, _ = ProblemData.objects.get_or_create(problem=root)
        zip_bytes = io.BytesIO()
        with zipfile.ZipFile(zip_bytes, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('1.in', '1\n')
            archive.writestr('1.out', '1\n')
        root_data.zipfile.save('mirror_download_owner.zip', ContentFile(zip_bytes.getvalue()), save=True)

        mirror = create_problem(
            code='mirror_download_child_owner',
            is_public=True,
            authors=('staff_problem_edit_own_no_staff',),
            mirror_of=root,
            types=('type',),
        )
        mirror.refresh_from_db()

        self.client.force_login(self.users['staff_problem_edit_own'])
        file_response = self.client.get(reverse('problem_data_file', args=[mirror.code, 'mirror_download_owner.zip']))
        self.assertEqual(file_response.status_code, 200)

    def test_detach_keeps_legacy_archive_blocked_until_local_data_is_applied(self):
        root = create_problem(code='mirror_unset_root', is_public=True)
        mirror = create_problem(code='mirror_unset_child', mirror_of=root, authors=('staff_problem_edit_all',))
        data = ProblemData.objects.create(problem=mirror, zipfile='mirror_unset_child/legacy.zip',
                                          archive_source_problem=root)
        Problem.objects.filter(pk=mirror.pk).update(is_locked=False)
        mirror.mirror_of = None
        mirror.save()
        data.refresh_from_db()
        self.assertEqual(data.archive_source_problem_id, root.pk)
        self.assertEqual(data.zipfile.name, 'mirror_unset_child/legacy.zip')
        self.client.force_login(self.users['staff_problem_edit_all'])
        response = self.client.get(reverse('problem_data_file', args=[mirror.code, 'legacy.zip']))
        self.assertEqual(response.status_code, 404)

    def test_detached_problem_with_foreign_archive_source_is_blocked(self):
        root = create_problem(
            code='mirror_foreign_root',
            is_public=True,
            authors=('staff_problem_edit_own',),
            types=('type',),
        )
        target = create_problem(
            code='mirror_foreign_target',
            is_public=True,
            authors=('staff_problem_edit_own_no_staff',),
            types=('type',),
        )
        target_data, _ = ProblemData.objects.get_or_create(problem=target)
        zip_bytes = io.BytesIO()
        with zipfile.ZipFile(zip_bytes, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('1.in', '1\n')
            archive.writestr('1.out', '1\n')
        target_data.zipfile.save('mirror_foreign.zip', ContentFile(zip_bytes.getvalue()), save=True)
        target_data.archive_source_problem = root
        target_data.save(update_fields=['archive_source_problem'])

        self.client.force_login(self.users['staff_problem_edit_own_no_staff'])
        response = self.client.get(reverse('problem_data_file', args=[target.code, 'mirror_foreign.zip']))
        self.assertEqual(response.status_code, 404)

    def test_problem_data_get_does_not_scrub_stale_foreign_archive(self):
        root = create_problem(
            code='mirror_scrub_root',
            is_public=True,
            authors=('staff_problem_edit_own',),
            types=('type',),
        )
        target = create_problem(
            code='mirror_scrub_target',
            is_public=True,
            authors=('staff_problem_edit_own_no_staff',),
            types=('type',),
        )
        target_data, _ = ProblemData.objects.get_or_create(problem=target)
        zip_bytes = io.BytesIO()
        with zipfile.ZipFile(zip_bytes, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('1.in', '1\n')
            archive.writestr('1.out', '1\n')
        target_data.zipfile.save('mirror_scrub.zip', ContentFile(zip_bytes.getvalue()), save=True)
        target_data.archive_source_problem = root
        target_data.save(update_fields=['archive_source_problem'])

        self.client.force_login(self.users['staff_problem_edit_own_no_staff'])
        response = self.client.get(reverse('problem_data', args=[target.code]))
        self.assertEqual(response.status_code, 200)
        target_data.refresh_from_db()
        self.assertTrue(bool(target_data.zipfile))
        self.assertEqual(target_data.archive_source_problem_id, root.pk)


@override_settings(LANGUAGE_CODE='en-US', LANGUAGES=(('en', 'English'),))
class SolutionTestCase(CommonDataMixin, TestCase):
    @classmethod
    def setUpTestData(self):
        super().setUpTestData()
        self.users.update({
            'staff_solution_see_all': create_user(
                username='staff_solution_see_all',
                user_permissions=('see_private_solution',),
            ),
        })

        _now = timezone.now()

        self.basic_solution = create_solution(problem='basic')

        self.private_solution = create_solution(
            problem='private',
            is_public=False,
            publish_on=_now - timezone.timedelta(days=100),
        )

        self.unpublished_problem = create_problem(
            code='unpublished',
            name='Unpublished',
            authors=('staff_problem_edit_own',),
        )
        self.unpublished_solution = create_solution(
            problem=self.unpublished_problem,
            is_public=False,
            publish_on=_now + timezone.timedelta(days=100),
            authors=('normal',),
        )

    def test_unpublished_solution(self):
        self.assertEqual(str(self.unpublished_solution), 'Editorial for Unpublished')

    def test_basic_solution_methods(self):
        data = {
            'superuser': {
                'is_accessible_by': self.assertTrue,
            },
            'staff_solution_see_all': {
                'is_accessible_by': self.assertTrue,
            },
            'normal': {
                'is_accessible_by': self.assertTrue,
            },
            'anonymous': {
                'is_accessible_by': self.assertTrue,
            },
        }
        self._test_object_methods_with_users(self.basic_solution, data)

    def test_private_solution_methods(self):
        data = {
            'superuser': {
                'is_accessible_by': self.assertTrue,
            },
            'staff_solution_see_all': {
                'is_accessible_by': self.assertTrue,
            },
            'staff_problem_edit_own': {
                'is_accessible_by': self.assertFalse,
            },
            'staff_problem_see_all': {
                'is_accessible_by': self.assertFalse,
            },
            'staff_problem_edit_all': {
                'is_accessible_by': self.assertTrue,
            },
            'staff_problem_edit_public': {
                'is_accessible_by': self.assertFalse,
            },
            'normal': {
                'is_accessible_by': self.assertFalse,
            },
            'anonymous': {
                'is_accessible_by': self.assertFalse,
            },
        }
        self._test_object_methods_with_users(self.private_solution, data)

    def test_unpublished_solution_methods(self):
        data = {
            'staff_solution_see_all': {
                'is_accessible_by': self.assertTrue,
            },
            'staff_problem_edit_own': {
                'is_accessible_by': self.assertTrue,
            },
            'staff_problem_edit_all': {
                'is_accessible_by': self.assertTrue,
            },
            'staff_problem_edit_public': {
                'is_accessible_by': self.assertFalse,
            },
            'normal': {
                'is_accessible_by': self.assertFalse,
            },
            'anonymous': {
                'is_accessible_by': self.assertFalse,
            },
        }
        self._test_object_methods_with_users(self.unpublished_solution, data)


class DisallowedCharactersValidatorTestCase(SimpleTestCase):
    def test_valid(self):
        with self.settings(DMOJ_PROBLEM_STATEMENT_DISALLOWED_CHARACTERS={'“', '”', '‘', '’'}):
            self.assertIsNone(disallowed_characters_validator(''))
            self.assertIsNone(disallowed_characters_validator('"\'string\''))

        with self.settings(DMOJ_PROBLEM_STATEMENT_DISALLOWED_CHARACTERS=set()):
            self.assertIsNone(disallowed_characters_validator(''))
            self.assertIsNone(disallowed_characters_validator('“”‘’'))

    def test_invalid(self):
        with self.settings(DMOJ_PROBLEM_STATEMENT_DISALLOWED_CHARACTERS={'“', '”', '‘', '’'}):
            with self.assertRaises(ValidationError, msg='Disallowed characters: “'):
                disallowed_characters_validator('“')
            with self.assertRaisesRegex(ValidationError, 'Disallowed characters: (?=.*‘)(?=.*’)'):
                disallowed_characters_validator('‘’')
