from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from judge.utils.tests.test_batch_scoring_migration import restore_latest_schema


class LegacyIOIMigrationTests(TransactionTestCase):
    def test_conversion_preserves_ranking_rules_and_saved_results(self):
        previous = [('judge', '0287_retire_atcoder_contest_format')]
        current = [('judge', '0288_retire_legacy_ioi_contest_format')]
        try:
            executor = MigrationExecutor(connection)
            executor.migrate(previous)
            old = executor.loader.project_state(previous).apps
            Contest = old.get_model('judge', 'Contest')
            now = timezone.now()
            cases = [
                ('ioi_default', None, (True, False, False)),
                ('ioi_empty', {}, (True, False, False)),
                ('ioi_total_time', {'cumtime': True}, (False, False, False)),
                ('ioi_last_time', {'last_score_altering': True}, (False, True, True)),
                ('ioi_both_times', {'cumtime': True, 'last_score_altering': True}, (False, False, True)),
            ]
            for key, config, _ in cases:
                Contest.objects.create(key=key, name=key, start_time=now, end_time=now,
                                       format_name='ioi', format_config=config, frozen_last_minutes=15)
            modern_ioi = Contest.objects.create(key='current_ioi', name='Current IOI', start_time=now, end_time=now,
                                                format_name='ioi16', format_config={'cumtime': True},
                                                frozen_last_minutes=15, has_hidden_subtasks=True)
            modern_ioi_before = Contest.objects.values().get(pk=modern_ioi.pk)
            ioi_contest = Contest.objects.get(key='ioi_total_time')
            user = old.get_model('auth', 'User').objects.create(username='legacy-ioi-migration')
            profile = old.get_model('judge', 'Profile').objects.create(user=user)
            participation = old.get_model('judge', 'ContestParticipation').objects.create(
                contest=ioi_contest, user=profile, score=51, cumtime=124,
                format_data={'1': {'points': 51, 'time': 124}},
            )
            rating = old.get_model('judge', 'Rating').objects.create(
                contest=ioi_contest, user=profile, participation=participation,
                rank=1, rating=1520, mean=1500, performance=1700, last_rated=now,
            )
            standings_before = type(participation).objects.values().get(pk=participation.pk)
            rating_before = type(rating).objects.values().get(pk=rating.pk)

            executor = MigrationExecutor(connection)
            executor.migrate(current)
            new = executor.loader.project_state(current).apps
            Contest = new.get_model('judge', 'Contest')
            for key, _, (score_only, lso, secondary_tiebreaker) in cases:
                with self.subTest(contest=key):
                    contest = Contest.objects.get(key=key)
                    self.assertEqual(contest.format_name, 'vnoj')
                    self.assertEqual(contest.format_config, {
                        'score_only': score_only, 'LSO': lso, 'penalty': 0,
                        'secondary_tiebreaker': secondary_tiebreaker,
                    })
                    self.assertEqual(contest.frozen_last_minutes, 0)
            self.assertEqual(Contest.objects.values().get(pk=modern_ioi.pk), modern_ioi_before)
            self.assertEqual(new.get_model('judge', 'ContestParticipation').objects.values().get(pk=participation.pk),
                             standings_before)
            self.assertEqual(new.get_model('judge', 'Rating').objects.values().get(pk=rating.pk), rating_before)
            with self.assertRaises(IntegrityError), transaction.atomic():
                Contest.objects.filter(pk=modern_ioi.pk).update(format_name='ioi')
        finally:
            restore_latest_schema()
