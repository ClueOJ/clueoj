import errno
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse
from reversion.models import Version

from judge.forms import ProblemEditForm
from judge.models import Comment, CommentLock, Contest, Language, Organization, Problem, ProblemData, Submission, \
    problem_data_storage
from judge.models.tests.util import create_contest, create_contest_participation, create_contest_problem, \
    create_organization, create_problem, create_problem_type, create_user
from judge.utils.organization_slug import OrganizationSlugEdit, OrganizationSlugError, organization_slug_edit
from judge.views.contests import ContestRanking

FIRST_CHANGE = datetime(2026, 12, 1, 8, 30, tzinfo=timezone.utc)


class OrganizationSlugTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = create_user('org_slug_owner', is_staff=True, user_permissions=('change_organization',))
        cls.admin = create_user('org_slug_admin', is_staff=True, is_superuser=True)
        cls.organization = create_organization(name='Old School', slug='old-school', admins=(cls.owner.username,))
        cls.first = create_problem(code='oldschool_a', organizations=(cls.organization.name,))
        cls.second = create_problem(code='oldschool_b', organizations=(cls.organization.name,))

    def setUp(self):
        self.client.defaults['HTTP_HOST'] = 'localhost'
        self.client.force_login(self.owner)
        self.data_root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(self.settings(DMOJ_PROBLEM_DATA_ROOT=str(self.data_root)))
        self.enterContext(patch.object(problem_data_storage, 'location', str(self.data_root)))

    def post_web(self, new_slug, when=FIRST_CHANGE, *, name=None):
        self.organization.refresh_from_db()
        with patch('judge.utils.organization_slug.timezone.now', return_value=when):
            return self.client.post(reverse('edit_organization', args=(self.organization.slug,)), {
                'name': name or self.organization.name,
                'slug': new_slug,
                'about': 'Organization profile',
                'admins': self.owner.profile.pk,
            })

    def post_admin(self, new_slug, *, name=None, url=None):
        self.client.force_login(self.admin)
        self.organization.refresh_from_db()
        return self.client.post(url or reverse('admin:judge_organization_change', args=(self.organization.pk,)), {
            'name': name or self.organization.name,
            'slug': new_slug,
            'short_name': self.organization.short_name,
            'about': 'Organization profile',
            'paid_until': date(2099, 12, 31).isoformat(),
            'admins': self.owner.profile.pk,
            '_save': 'Save',
        })

    def make_test_data(self, problem):
        folder = self.data_root / problem.code
        folder.mkdir()
        (folder / 'init.yml').write_text('test_cases: []')
        (folder / 'tests.zip').write_bytes(b'local test fixture')
        return ProblemData.objects.create(problem=problem, zipfile=f'{problem.code}/tests.zip')

    def assert_state(self, slug, first, second, changed_at):
        self.organization.refresh_from_db()
        self.first.refresh_from_db()
        self.second.refresh_from_db()
        self.assertEqual(self.organization.slug, slug)
        self.assertEqual(self.first.code, first)
        self.assertEqual(self.second.code, second)
        self.assertEqual(self.organization.slug_changed_at, changed_at)

    def test_web_change_preserves_problem_relationships_and_moves_test_data(self):
        download = self.make_test_data(self.first)
        contest = create_contest(key='oldschool_a', organizations=(self.organization.name,))
        contest_problem = create_contest_problem(contest=contest, problem=self.first, order=1)
        participant = create_contest_participation(contest=contest, user=self.owner.profile)
        comment = Comment.objects.create(author=self.owner.profile, page='p:oldschool_a', body='Test comment')
        comment_lock = CommentLock.objects.create(page='s:oldschool_a')
        contest_comment = Comment.objects.create(author=self.owner.profile, page='c:oldschool_a', body='Contest comment')
        contest_lock = CommentLock.objects.create(page='c:oldschool_a')

        response = self.post_web('new-school')
        self.assertRedirects(response, reverse('organization_home', args=('new-school',)), fetch_redirect_response=False)
        self.assert_state('new-school', 'newschool_a', 'newschool_b', FIRST_CHANGE)
        self.assertEqual(contest_problem.problem_id, self.first.pk)
        contest.refresh_from_db()
        self.assertEqual(contest.key, 'newschool_a')
        self.assertEqual(contest_problem.contest_id, contest.pk)
        self.assertEqual(participant.contest_id, contest.pk)
        self.assertEqual(contest.get_absolute_url(), reverse('contest_view', args=('newschool_a',)))
        download.refresh_from_db()
        comment.refresh_from_db()
        comment_lock.refresh_from_db()
        contest_comment.refresh_from_db()
        contest_lock.refresh_from_db()
        self.assertEqual(download.zipfile.name, 'newschool_a/tests.zip')
        self.assertEqual(comment.page, 'p:newschool_a')
        self.assertEqual(comment_lock.page, 's:newschool_a')
        self.assertEqual(contest_comment.page, 'c:newschool_a')
        self.assertEqual(contest_lock.page, 'c:newschool_a')
        self.assertFalse((self.data_root / 'oldschool_a').exists())
        self.assertEqual((self.data_root / 'newschool_a' / 'tests.zip').read_bytes(), b'local test fixture')

    def test_web_cooldown_rejects_a_microsecond_before_seven_days_and_allows_exact_boundary(self):
        self.assertEqual(self.post_web('new-school').status_code, 302)
        available_at = FIRST_CHANGE + timedelta(days=7)

        response = self.post_web('third-school', available_at - timedelta(microseconds=1), name='Uncommitted name')
        self.assertEqual(response.status_code, 200)
        self.assertIn('You can change this slug again on', str(response.context['form'].errors['slug']))
        self.assertContains(response, 'UTC+7')
        self.assert_state('new-school', 'newschool_a', 'newschool_b', FIRST_CHANGE)
        self.assertEqual(self.organization.name, 'Old School')

        self.assertEqual(self.post_web('third-school', available_at).status_code, 302)
        self.assert_state('third-school', 'thirdschool_a', 'thirdschool_b', available_at)
        self.assertEqual(self.post_web('fourth-school', available_at + timedelta(days=6)).status_code, 200)

    def test_same_prefix_web_rename_preserves_all_identifiers_and_starts_cooldown(self):
        Organization.objects.filter(pk=self.organization.pk).update(slug='old-school_2')
        other = create_organization(name='Other School', slug='other-school')
        self.first.organizations.add(other)
        modern = create_problem(code='oldschool2_current', organizations=(self.organization.name,))
        legacy = create_problem(code='legacy', organizations=(self.organization.name,))
        contest = create_contest(key='oldschool_round', organizations=(self.organization.name, other.name))
        legacy_contest = create_contest(key='round', organizations=(self.organization.name,))
        Submission.objects.create(
            user=self.owner.profile, problem=self.first, language=Language.get_python3(), status='P',
        )
        download = self.make_test_data(legacy)

        with patch.object(problem_data_storage, 'rename_locked') as rename:
            response = self.post_web('oldschool2')
        rename.assert_not_called()
        self.assertRedirects(response, reverse('organization_home', args=('oldschool2',)),
                             fetch_redirect_response=False)
        self.assert_state('oldschool2', 'oldschool_a', 'oldschool_b', FIRST_CHANGE)
        for obj, field, value in ((modern, 'code', 'oldschool2_current'), (legacy, 'code', 'legacy'),
                                  (contest, 'key', 'oldschool_round'), (legacy_contest, 'key', 'round')):
            obj.refresh_from_db()
            self.assertEqual(getattr(obj, field), value)
        download.refresh_from_db()
        self.assertEqual(download.zipfile.name, 'legacy/tests.zip')
        self.assertTrue((self.data_root / 'legacy' / 'tests.zip').exists())

        available_at = FIRST_CHANGE + timedelta(days=7)
        response = self.post_web('old-school2', available_at - timedelta(microseconds=1))
        self.assertEqual(response.status_code, 200)
        self.assertIn('You can change this slug again on', str(response.context['form'].errors['slug']))
        self.assert_state('oldschool2', 'oldschool_a', 'oldschool_b', FIRST_CHANGE)
        self.assertEqual(self.post_web('old-school2', available_at).status_code, 302)
        self.assert_state('old-school2', 'oldschool_a', 'oldschool_b', available_at)

    def test_same_prefix_admin_rename_leaves_cooldown_and_identifiers_intact(self):
        contest = create_contest(key='round', organizations=(self.organization.name,))
        self.assertEqual(self.post_admin('oldschool').status_code, 302)
        self.assert_state('oldschool', 'oldschool_a', 'oldschool_b', None)

        self.client.force_login(self.owner)
        self.assertEqual(self.post_web('old-school').status_code, 302)
        with patch('judge.utils.organization_slug.timezone.now', return_value=FIRST_CHANGE + timedelta(days=1)):
            self.assertEqual(self.post_admin('oldschool').status_code, 302)
        self.assert_state('oldschool', 'oldschool_a', 'oldschool_b', FIRST_CHANGE)
        contest.refresh_from_db()
        self.assertEqual(contest.key, 'round')

    def test_web_saving_unchanged_slug_does_not_set_or_restart_cooldown(self):
        self.assertEqual(self.post_web('old-school', name='New profile name').status_code, 302)
        self.assert_state('old-school', 'oldschool_a', 'oldschool_b', None)
        self.assertEqual(self.organization.name, 'New profile name')
        self.assertEqual(self.post_web('new-school').status_code, 302)
        self.assertEqual(self.post_web('new-school', FIRST_CHANGE + timedelta(days=1)).status_code, 302)
        self.assert_state('new-school', 'newschool_a', 'newschool_b', FIRST_CHANGE)

    def test_queued_submission_for_mirror_blocks_root_problem_rename(self):
        mirror = create_problem(code='mirror_a', mirror_of=self.first)
        queued = Submission.objects.create(
            user=self.owner.profile, problem=mirror, language=Language.get_python3(), status='QU',
        )

        response = self.post_web('new-school')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Wait for active submissions', str(response.context['form'].errors['slug']))
        self.assert_state('old-school', 'oldschool_a', 'oldschool_b', None)

        Submission.objects.filter(pk=queued.pk).update(status='D')
        self.assertEqual(self.post_web('new-school').status_code, 302)
        self.assert_state('new-school', 'newschool_a', 'newschool_b', FIRST_CHANGE)

    def test_one_conflicting_problem_rolls_back_web_edit_without_consuming_change(self):
        self.make_test_data(self.first)
        self.make_test_data(self.second)
        occupied = create_problem(code='newschool_b')

        response = self.post_web('new-school', name='Uncommitted name')
        self.assertEqual(response.status_code, 200)
        self.assertIn('newschool_b', str(response.context['form'].errors['slug']))
        self.assert_state('old-school', 'oldschool_a', 'oldschool_b', None)
        self.assertEqual(self.organization.name, 'Old School')
        self.assertTrue((self.data_root / 'oldschool_a' / 'init.yml').exists())
        self.assertTrue((self.data_root / 'oldschool_b' / 'init.yml').exists())
        self.assertFalse((self.data_root / 'newschool_a').exists())

        occupied.delete()
        self.assertEqual(self.post_web('new-school').status_code, 302)
        self.assert_state('new-school', 'newschool_a', 'newschool_b', FIRST_CHANGE)

    def test_occupied_organization_slug_blocks_both_problem_and_contest_changes(self):
        create_organization(name='New School', slug='new-school')
        contest = create_contest(key='oldschool_round', organizations=(self.organization.name,))
        response = self.post_web('new-school')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['form'].has_error('slug', 'unique'))
        self.assert_state('old-school', 'oldschool_a', 'oldschool_b', None)
        contest.refresh_from_db()
        self.assertEqual(contest.key, 'oldschool_round')

    def test_occupied_organization_slug_blocks_same_prefix_rename(self):
        create_organization(name='Other School', slug='oldschool')
        response = self.post_web('oldschool')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['form'].has_error('slug', 'unique'))
        response = self.post_admin('oldschool')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['adminform'].form.has_error('slug', 'unique'))
        self.assert_state('old-school', 'oldschool_a', 'oldschool_b', None)

    def test_one_conflicting_contest_rolls_back_web_edit_before_moving_any_test_data(self):
        self.make_test_data(self.first)
        first = create_contest(key='oldschool_round_a', organizations=(self.organization.name,))
        second = create_contest(key='oldschool_round_b', organizations=(self.organization.name,))
        occupied = create_contest(key='newschool_round_b')
        with patch.object(problem_data_storage, 'rename_locked') as rename:
            response = self.post_web('new-school', name='Uncommitted name')
        rename.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertIn('Contest key "newschool_round_b" is already in use.',
                      response.context['form'].errors['slug'])
        self.assert_state('old-school', 'oldschool_a', 'oldschool_b', None)
        self.assertEqual(self.organization.name, 'Old School')
        self.assertTrue((self.data_root / 'oldschool_a' / 'init.yml').exists())
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.key, second.key), ('oldschool_round_a', 'oldschool_round_b'))

        occupied.delete()
        self.assertEqual(self.post_web('new-school').status_code, 302)
        self.assert_state('new-school', 'newschool_a', 'newschool_b', FIRST_CHANGE)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.key, second.key), ('newschool_round_a', 'newschool_round_b'))

    def test_duplicate_contest_keys_within_the_batch_block_the_rename(self):
        first = create_contest(key='oldschool_round', organizations=(self.organization.name,))
        legacy = create_contest(key='round', organizations=(self.organization.name,))
        response = self.post_web('new-school')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Contest key "newschool_round" is already in use.', response.context['form'].errors['slug'])
        self.assert_state('old-school', 'oldschool_a', 'oldschool_b', None)
        first.refresh_from_db()
        legacy.refresh_from_db()
        self.assertEqual((first.key, legacy.key), ('oldschool_round', 'round'))

    def test_local_judge_refresh_runs_only_after_successful_commit(self):
        url = 'http://judge:9001/update/problems'
        occupied = create_problem(code='newschool_b')
        with self.settings(LOCAL_JUDGE_PROBLEM_REFRESH_URL=url, STORAGE_CATALOG_SYNC_ENABLED=False):
            with patch('judge.utils.organization_slug.requests.post') as post:
                with self.captureOnCommitCallbacks(execute=True):
                    self.assertEqual(self.post_web('new-school').status_code, 200)
                post.assert_not_called()
                occupied.delete()
                with self.captureOnCommitCallbacks(execute=True):
                    self.assertEqual(self.post_web('new-school').status_code, 302)
                    post.assert_not_called()
                post.assert_called_once_with(url, timeout=5)

    def test_admin_ignores_and_preserves_existing_cooldown(self):
        self.assertEqual(self.post_web('new-school').status_code, 302)
        self.assertEqual(self.post_admin('admin-school').status_code, 302)
        self.assertEqual(self.post_admin('staff-school').status_code, 302)
        self.assert_state('staff-school', 'staffschool_a', 'staffschool_b', FIRST_CHANGE)

        self.client.force_login(self.owner)
        available_at = FIRST_CHANGE + timedelta(days=7)
        self.assertEqual(self.post_web('next-school', available_at - timedelta(seconds=1)).status_code, 200)
        self.assertEqual(self.post_web('next-school', available_at).status_code, 302)
        self.assert_state('next-school', 'nextschool_a', 'nextschool_b', available_at)

    def test_admin_rename_before_any_web_rename_keeps_cooldown_empty(self):
        self.assertEqual(self.post_admin('admin-school').status_code, 302)
        self.assert_state('admin-school', 'adminschool_a', 'adminschool_b', None)
        self.client.force_login(self.owner)
        self.assertEqual(self.post_web('new-school').status_code, 302)
        self.assert_state('new-school', 'newschool_a', 'newschool_b', FIRST_CHANGE)

    def test_one_conflicting_problem_rolls_back_admin_edit_and_leaves_cooldown(self):
        self.assertEqual(self.post_web('new-school').status_code, 302)
        create_problem(code='adminschool_b')
        response = self.post_admin('admin-school', name='Uncommitted admin name')
        self.assertEqual(response.status_code, 200)
        self.assertIn('adminschool_b', str(response.context['adminform'].form.errors['slug']))
        self.assert_state('new-school', 'newschool_a', 'newschool_b', FIRST_CHANGE)
        self.assertEqual(self.organization.name, 'Old School')

    def test_admin_contest_conflict_rolls_back_and_legacy_contest_renames_without_changing_cooldown(self):
        contest = create_contest(key='round', organizations=(self.organization.name,))
        self.assertEqual(self.post_web('new-school').status_code, 302)
        contest.refresh_from_db()
        self.assertEqual(contest.key, 'newschool_round')

        occupied = create_contest(key='adminschool_round')
        response = self.post_admin('admin-school')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Contest key "adminschool_round" is already in use.',
                      response.context['adminform'].form.errors['slug'])
        self.assert_state('new-school', 'newschool_a', 'newschool_b', FIRST_CHANGE)
        contest.refresh_from_db()
        self.assertEqual(contest.key, 'newschool_round')

        occupied.delete()
        self.assertEqual(self.post_admin('admin-school').status_code, 302)
        self.assert_state('admin-school', 'adminschool_a', 'adminschool_b', FIRST_CHANGE)
        contest.refresh_from_db()
        self.assertEqual(contest.key, 'adminschool_round')

    def test_admin_revision_cannot_restore_an_old_slug(self):
        self.assertEqual(self.post_web('old-school', name='Previous name').status_code, 302)
        version = Version.objects.get_for_object(self.organization).first()
        self.assertEqual(self.post_web('new-school').status_code, 302)
        url = reverse('admin:judge_organization_revision', args=(self.organization.pk, version.pk))
        response = self.post_admin('old-school', url=url)
        self.assertRedirects(response, reverse('admin:judge_organization_history', args=(self.organization.pk,)),
                             fetch_redirect_response=False)
        self.assert_state('new-school', 'newschool_a', 'newschool_b', FIRST_CHANGE)

    def test_organization_slug_revision_only_records_the_organization(self):
        create_contest(key='oldschool_round', organizations=(self.organization.name,))
        for save, slug in ((self.post_web, 'new-school'), (self.post_admin, 'staff-school')):
            with self.subTest(slug=slug):
                self.assertEqual(save(slug).status_code, 302)
                version = Version.objects.get_for_object(self.organization).first()
                self.assertEqual(version.field_dict['slug'], slug)
                self.assertCountEqual(version.revision.version_set.values_list('content_type__model', flat=True),
                                      ['organization'])

    def test_ranking_render_keeps_the_revision_it_started_with(self):
        ranking = ContestRanking()
        ranking.object = SimpleNamespace(key='oldschool_round', effective_hidden_subtasks=False)
        ranking.request = SimpleNamespace(LANGUAGE_CODE='en')
        ranking.is_frozen = False
        with patch('judge.views.contests.contest_ranking_revision', side_effect=('before', 'after')) as revision:
            self.assertTrue(ranking.cache_key.endswith('_before'))
            ranking.show_virtual = True
            self.assertTrue(ranking.cache_key.endswith('_before'))
        revision.assert_called_once_with('oldschool_round')

    def test_files_and_database_roll_back_if_the_second_move_fails(self):
        first_data = self.make_test_data(self.first)
        second_data = self.make_test_data(self.second)
        rename = problem_data_storage.rename_locked

        def fail_second_move(old, new):
            if old == 'oldschool_b':
                raise OSError(errno.EIO, 'simulated disk failure')
            rename(old, new)

        with patch.object(problem_data_storage, 'rename_locked', side_effect=fail_second_move):
            with self.assertLogs('judge.utils.organization_slug', level='WARNING'):
                response = self.post_web('new-school')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Could not move the test data', str(response.context['form'].errors['slug']))
        self.assert_state('old-school', 'oldschool_a', 'oldschool_b', None)
        self.assertTrue((self.data_root / 'oldschool_a' / 'init.yml').exists())
        self.assertTrue((self.data_root / 'oldschool_b' / 'init.yml').exists())
        self.assertFalse((self.data_root / 'newschool_a').exists())
        first_data.refresh_from_db()
        second_data.refresh_from_db()
        self.assertEqual(first_data.zipfile.name, 'oldschool_a/tests.zip')
        self.assertEqual(second_data.zipfile.name, 'oldschool_b/tests.zip')
        self.assertEqual(self.post_web('new-school').status_code, 302)

    def test_legacy_code_gets_new_prefix_when_problem_prefix_changes(self):
        legacy = create_problem(code='legacy', organizations=(self.organization.name,))
        self.assertEqual(self.post_web('new-school').status_code, 302)
        legacy.refresh_from_db()
        self.assertEqual(legacy.code, 'newschool_legacy')

    def test_digit_only_prefix_change_checks_retained_problem_codes_and_leaves_contests_intact(self):
        Organization.objects.filter(pk=self.organization.pk).update(slug='old-school-2')
        conflicting = create_problem(code='oldschool2_a', organizations=(self.organization.name,))
        modern = create_problem(code='oldschool2_current', organizations=(self.organization.name,))
        contest = create_contest(key='oldschool_round', organizations=(self.organization.name,))
        legacy_contest = create_contest(key='round', organizations=(self.organization.name,))

        response = self.post_web('old-school')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Problem code "oldschool_a" is already in use.', response.context['form'].errors['slug'])
        self.assert_state('old-school-2', 'oldschool_a', 'oldschool_b', None)
        modern.refresh_from_db()
        self.assertEqual(modern.code, 'oldschool2_current')

        conflicting.delete()
        self.assertEqual(self.post_web('old-school').status_code, 302)
        self.assert_state('old-school', 'oldschool_a', 'oldschool_b', FIRST_CHANGE)
        modern.refresh_from_db()
        contest.refresh_from_db()
        legacy_contest.refresh_from_db()
        self.assertEqual(modern.code, 'oldschool_current')
        self.assertEqual((contest.key, legacy_contest.key), ('oldschool_round', 'round'))

    def test_rename_replaces_the_old_letter_only_prefix_on_legacy_problems(self):
        Organization.objects.filter(pk=self.organization.pk).update(slug='old-school-2')
        modern = create_problem(code='oldschool2_current', organizations=(self.organization.name,))
        contest = create_contest(key='oldschool_round', organizations=(self.organization.name,))

        self.assertEqual(self.post_web('new-school-3').status_code, 302)
        self.assert_state('new-school-3', 'newschool3_a', 'newschool3_b', FIRST_CHANGE)
        modern.refresh_from_db()
        contest.refresh_from_db()
        self.assertEqual(modern.code, 'newschool3_current')
        self.assertEqual(contest.key, 'newschool_round')

    def test_shared_problem_requires_existing_problem_edit_permission(self):
        other = create_organization(name='Other School', slug='other-school')
        self.second.organizations.add(other)
        response = self.post_web('new-school')
        self.assertEqual(response.status_code, 200)
        self.assertIn('edit every shared problem', str(response.context['form'].errors['slug']))
        self.assert_state('old-school', 'oldschool_a', 'oldschool_b', None)
        self.assertEqual(self.post_admin('new-school').status_code, 302)
        self.assert_state('new-school', 'newschool_a', 'newschool_b', None)
        self.assertTrue(self.second.organizations.filter(pk=other.pk).exists())

    def test_stale_problem_save_does_not_revert_the_code(self):
        stale_problem = Problem.objects.get(pk=self.first.pk)
        self.assertEqual(self.post_web('new-school').status_code, 302)
        stale_problem.name = 'Updated title'
        stale_problem.save()
        self.assert_state('new-school', 'newschool_a', 'newschool_b', FIRST_CHANGE)
        self.assertEqual(self.first.name, 'Updated title')

    def test_refreshed_problem_can_be_saved_after_an_organization_rename(self):
        refreshed = Problem.objects.get(pk=self.first.pk)
        self.assertEqual(self.post_web('new-school').status_code, 302)
        refreshed.refresh_from_db(fields=['code'])
        refreshed.name = 'Updated title'
        refreshed.save()
        self.assert_state('new-school', 'newschool_a', 'newschool_b', FIRST_CHANGE)
        self.assertEqual(self.first.name, 'Updated title')

    def test_stale_contest_save_does_not_revert_the_key(self):
        contest = create_contest(key='oldschool_round', organizations=(self.organization.name,))
        stale = Contest.objects.get(pk=contest.pk)
        self.assertEqual(self.post_web('new-school').status_code, 302)
        stale.name = 'Updated contest title'
        stale.save()
        contest.refresh_from_db()
        self.assertEqual(contest.key, 'newschool_round')
        self.assertEqual(contest.name, 'Updated contest title')

    def test_shared_contest_requires_existing_contest_edit_permission(self):
        other = create_organization(name='Other School', slug='other-school')
        shared = create_contest(key='oldschool_round', organizations=(self.organization.name, other.name))
        response = self.post_web('new-school')
        self.assertEqual(response.status_code, 200)
        self.assertIn('edit every shared contest', str(response.context['form'].errors['slug']))
        self.assert_state('old-school', 'oldschool_a', 'oldschool_b', None)
        self.assertEqual(self.post_admin('new-school').status_code, 302)
        shared.refresh_from_db()
        self.assertEqual(shared.key, 'newschool_round')
        self.assertTrue(shared.organizations.filter(pk=other.pk).exists())


class OrganizationProblemCreationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = create_user('clue_problem_owner', user_permissions=(
            'create_organization_problem', 'import_polygon_package',
        ))
        cls.org = create_organization(name='Clue', slug='clue001', paid_until=date(2099, 12, 31),
                                      admins=(cls.owner.username,))
        cls.legacy = create_problem(code='clue_legacy', organizations=(cls.org.name,))
        cls.problem_type = create_problem_type('type')

    def setUp(self):
        self.client.defaults['HTTP_HOST'] = 'localhost'
        self.client.force_login(self.owner)
        self.problem_data = {
            'name': 'Problem statement', 'description': 'Statement', 'time_limit': 1,
            'memory_limit': 65536, 'points': 1, 'group': self.legacy.group_id, 'types': [self.problem_type.pk],
            'testcase_visibility_mode': self.legacy.testcase_visibility_mode,
        }

    def test_standard_creation_requires_digits_in_the_prefix(self):
        url = reverse('problem_create_organization', args=(self.org.slug,))
        form = self.client.get(url).context['form']
        self.assertEqual(form.initial['code'], 'clue001_')
        response = self.client.post(url, {**self.problem_data, 'code': 'clue_task'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['form'].has_error('code', 'problem_id_invalid_prefix'))
        self.assertFalse(Problem.objects.filter(code='clue_task').exists())

        response = self.client.post(url, {**self.problem_data, 'code': 'clue001_task'})
        self.assertRedirects(response, reverse('problem_detail', args=('clue001_task',)), fetch_redirect_response=False)
        self.assertTrue(Problem.objects.filter(code='clue001_task', organizations=self.org).exists())

    def test_polygon_import_prefills_the_prefix_with_digits(self):
        url = reverse('problem_import_polygon_organization', args=(self.org.slug,))
        response = self.client.get(url)
        self.assertEqual(response.context['form'].initial['code'], 'clue001_')

    def test_existing_problem_can_be_edited_with_its_legacy_code(self):
        form = ProblemEditForm(
            data={**self.problem_data, 'code': self.legacy.code}, instance=self.legacy,
            org_pk=self.org.pk, user=self.owner,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().code, 'clue_legacy')


class OrganizationSlugConcurrencyTests(TransactionTestCase):
    @skipUnlessDBFeature('has_select_for_update')
    def test_two_changes_from_same_slug_have_one_winner(self):
        owner = create_user('org_slug_concurrent_owner')
        org = create_organization(name='First Org', slug='first-org', admins=(owner.username,))
        problem = create_problem(code='firstorg_a', organizations=(org.name,))
        ready = Barrier(2, timeout=10)

        def rename(slug):
            close_old_connections()
            try:
                proposed = Organization.objects.get(pk=org.pk)
                proposed.slug = slug
                ready.wait()
                try:
                    with organization_slug_edit() as edit:
                        edit.apply(proposed, 'first-org', owner, apply_cooldown=True)
                        proposed.save(update_fields=['slug', 'slug_changed_at'])
                except OrganizationSlugError:
                    return None
                return slug
            finally:
                connection.close()

        with patch('judge.utils.organization_slug.timezone.now', return_value=FIRST_CHANGE):
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(rename, ('second-org', 'third-org')))
        org.refresh_from_db()
        problem.refresh_from_db()
        self.assertCountEqual(results, [None, org.slug])
        self.assertEqual(org.slug_changed_at, FIRST_CHANGE)
        self.assertEqual(problem.code, org.slug.replace('-', '') + '_a')

    @skipUnlessDBFeature('has_select_for_update')
    def test_conflict_created_after_preflight_rolls_back_first_problem(self):
        owner = create_user('org_slug_conflict_owner')
        org = create_organization(name='First Org', slug='first-org', admins=(owner.username,))
        first = create_problem(code='firstorg_a', organizations=(org.name,))
        second = create_problem(code='firstorg_b', organizations=(org.name,))
        new_code = 'secondorg_b'
        rename_problem = OrganizationSlugEdit.rename_problem

        def create_conflict():
            close_old_connections()
            try:
                create_problem(code=new_code)
            finally:
                connection.close()

        def rename_and_race(edit, problem, old, new):
            if new == new_code:
                with ThreadPoolExecutor(max_workers=1) as executor:
                    executor.submit(create_conflict).result(timeout=10)
            rename_problem(edit, problem, old, new)

        org.slug = 'second-org'
        with patch.object(OrganizationSlugEdit, 'rename_problem', rename_and_race):
            with self.assertRaisesMessage(OrganizationSlugError, f'Problem code "{new_code}" is already in use.'):
                with organization_slug_edit() as edit:
                    edit.apply(org, 'first-org', owner, apply_cooldown=True)
                    org.save(update_fields=['slug', 'slug_changed_at'])

        org.refresh_from_db()
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(org.slug, 'first-org')
        self.assertIsNone(org.slug_changed_at)
        self.assertEqual(first.code, 'firstorg_a')
        self.assertEqual(second.code, 'firstorg_b')
        self.assertTrue(Problem.objects.filter(code=new_code).exists())

    @skipUnlessDBFeature('has_select_for_update')
    def test_late_contest_conflict_rolls_back_contests_problem_and_test_directory(self):
        owner = create_user('org_slug_contest_conflict_owner')
        org = create_organization(name='First Org', slug='first-org', admins=(owner.username,))
        problem = create_problem(code='firstorg_a', organizations=(org.name,))
        first = create_contest(key='firstorg_round_a', organizations=(org.name,))
        second = create_contest(key='firstorg_round_b', organizations=(org.name,))
        new_key = 'secondorg_round_b'
        rename_contest = OrganizationSlugEdit.rename_contest
        rename_directory = problem_data_storage.rename_locked
        rollback_transaction_states = []

        def create_conflict():
            close_old_connections()
            try:
                create_contest(key=new_key)
            finally:
                connection.close()

        def rename_and_race(edit, contest, old, new):
            if new == new_key:
                with ThreadPoolExecutor(max_workers=1) as executor:
                    executor.submit(create_conflict).result(timeout=10)
            rename_contest(edit, contest, old, new)

        def track_rollback(old, new):
            if (old, new) == ('secondorg_a', 'firstorg_a'):
                rollback_transaction_states.append(connection.in_atomic_block)
            rename_directory(old, new)

        org.slug = 'second-org'
        with TemporaryDirectory() as folder, self.settings(DMOJ_PROBLEM_DATA_ROOT=folder), \
                patch.object(problem_data_storage, 'location', folder), \
                patch.object(problem_data_storage, 'rename_locked', side_effect=track_rollback):
            original = Path(folder, 'firstorg_a')
            original.mkdir()
            (original / 'init.yml').write_text('test_cases: []')
            with patch.object(OrganizationSlugEdit, 'rename_contest', rename_and_race):
                with self.assertRaisesMessage(OrganizationSlugError, f'Contest key "{new_key}" is already in use.'):
                    with organization_slug_edit() as edit:
                        edit.apply(org, 'first-org', owner, apply_cooldown=True)
                        org.save(update_fields=['slug', 'slug_changed_at'])
            self.assertTrue((original / 'init.yml').exists())
            self.assertFalse(Path(folder, 'secondorg_a').exists())

        self.assertEqual(rollback_transaction_states, [True])
        org.refresh_from_db()
        problem.refresh_from_db()
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(org.slug, 'first-org')
        self.assertIsNone(org.slug_changed_at)
        self.assertEqual(problem.code, 'firstorg_a')
        self.assertEqual((first.key, second.key), ('firstorg_round_a', 'firstorg_round_b'))
        self.assertTrue(Contest.objects.filter(key=new_key).exists())
