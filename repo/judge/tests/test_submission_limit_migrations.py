from datetime import timedelta

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone


class SubmissionLimitMigrationTests(TransactionTestCase):
    def upgrade(self, source, expected_pending):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.assertEqual(executor.loader.graph.leaf_nodes('judge'), [
            ('judge', '0262_merge_empty_tests_contest_pending'),
        ])
        try:
            # Remove both sibling migrations before exercising either upgrade.
            executor.migrate([('judge', '0260_problem_data_manifest')])
            executor = MigrationExecutor(connection)
            executor.migrate(source)
            old = executor.loader.project_state(source).apps
            contest_fields = {'max_pending_submissions': expected_pending} if expected_pending is not None else {}
            contest = old.get_model('judge', 'Contest').objects.create(
                key='quota_upgrade', name='Upgrade', start_time=timezone.now(),
                end_time=timezone.now() + timedelta(hours=1), conservative_state='ON',
                conservative_revision=3, **contest_fields,
            )
            group = old.get_model('judge', 'ProblemGroup').objects.create(name='quota_upgrade', full_name='Upgrade')
            problem = old.get_model('judge', 'Problem').objects.create(
                code='quota_upgrade', name='Upgrade', group=group, time_limit=1, memory_limit=65536, points=100,
            )
            empty_applied = source[0][1] == '0261_problem_data_tests_applied_empty'
            data_fields = {'tests_applied_empty': True} if empty_applied else {}
            data = old.get_model('judge', 'ProblemData').objects.create(problem=problem, **data_fields)
            language = old.get_model('judge', 'Language').objects.create(key='QUOTATEST', name='Quota test')
            user = old.get_model('auth', 'User').objects.create(username='quota_upgrade')
            profile = old.get_model('judge', 'Profile').objects.create(user=user, language=language)
            submission = old.get_model('judge', 'Submission').objects.create(
                user=profile, problem=problem, language=language, contest_object=contest,
                status='D', result='WA', points=57, case_points=57, case_total=100,
                batch_scoring={'dispatch_id': 'existing-run'},
            )
            executor = MigrationExecutor(connection)
            planned = {migration.name for migration, backwards in executor.migration_plan(latest) if not backwards}
            sibling = ('0261_contest_max_pending_submissions' if empty_applied else
                       '0261_problem_data_tests_applied_empty')
            self.assertEqual(planned, {sibling, '0262_merge_empty_tests_contest_pending'})
            executor.migrate(latest)
            executor = MigrationExecutor(connection)
            executor.loader.check_consistent_history(connection)
            current = executor.loader.project_state(latest).apps
            saved = current.get_model('judge', 'Contest').objects.get(pk=contest.pk)
            self.assertEqual(saved.max_pending_submissions, expected_pending)
            self.assertEqual((saved.conservative_state, saved.conservative_revision), ('ON', 3))
            self.assertEqual(current.get_model('judge', 'ProblemData').objects.get(pk=data.pk).tests_applied_empty,
                             empty_applied)
            saved = current.get_model('judge', 'Submission').objects.get(pk=submission.pk)
            self.assertEqual((saved.status, saved.points, saved.case_points, saved.batch_scoring),
                             ('D', 57, 57, {'dispatch_id': 'existing-run'}))
        finally:
            MigrationExecutor(connection).migrate(latest)

    def test_upgrade_from_main_preserves_empty_tests_and_inherits_site_limit(self):
        self.upgrade([('judge', '0261_problem_data_tests_applied_empty')], None)

    def test_upgrade_from_existing_local_quota_preserves_positive_limit(self):
        self.upgrade([('judge', '0261_contest_max_pending_submissions')], 99)
