from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from judge.contest_format.vnoj import VNOJContestFormat
from judge.models import ContestSubmission, Language, Submission
from judge.models.tests.util import create_contest, create_contest_participation, create_contest_problem


class VNOJRankingOptionsTests(TestCase):
    fixtures = ['language_all.json']

    @classmethod
    def setUpTestData(cls):
        start = timezone.now()
        cls.contest = create_contest(
            'vnoj_ranking_options', start_time=start, end_time=start + timedelta(hours=1),
            format_name='vnoj', frozen_last_minutes=5,
        )
        cls.problem = create_contest_problem(cls.contest, 'vnoj_ranking_problem')
        cls.first = create_contest_participation(cls.contest, 'vnoj_ranking_first')
        cls.second = create_contest_participation(cls.contest, 'vnoj_ranking_second')
        cls.third = create_contest_participation(cls.contest, 'vnoj_ranking_third')

        for participation, attempts in (
            (cls.first, ((40, 100),)),
            (cls.second, ((5, 0), (10, 0), (30, 100))),
            (cls.third, ((58, 100),)),
        ):
            for minute, points in attempts:
                submission = Submission.objects.create(
                    user=participation.user, problem=cls.problem.problem, language=Language.get_python3(),
                    status='D', result='AC' if points else 'WA',
                )
                Submission.objects.filter(pk=submission.pk).update(date=start + timedelta(minutes=minute))
                ContestSubmission.objects.create(
                    submission=submission, problem=cls.problem, participation=participation, points=points,
                )

    def test_same_score_can_ignore_time_even_with_penalties_configured(self):
        contest_format = VNOJContestFormat(self.contest, {'score_only': True, 'LSO': True, 'penalty': 5})
        for participation in (self.first, self.second, self.third):
            contest_format.update_participation(participation)
            participation.refresh_from_db()
            self.assertEqual((participation.score, participation.cumtime, participation.tiebreaker), (100, 0, 0))
            self.assertEqual((participation.frozen_cumtime, participation.frozen_tiebreaker), (0, 0))
            self.assertEqual(participation.format_data[str(self.problem.pk)]['penalty'], 0)
        self.assertEqual(self.first.frozen_score, 100)
        self.assertEqual(self.third.frozen_score, 0)
        self.assertEqual(self.third.format_data[str(self.problem.pk)]['pending'], 1)
        first_solves, total_ac = contest_format.get_first_solves_and_total_ac(
            [self.problem], [self.first, self.second, self.third],
        )
        self.assertIsNone(first_solves[str(self.problem.pk)])
        self.assertEqual(total_ac[str(self.problem.pk)], 3)

    def test_secondary_tiebreaker_defaults_on_and_can_be_disabled(self):
        for config, expected in (({}, (2400, 1800)), ({'secondary_tiebreaker': False}, (0, 0))):
            with self.subTest(config=config):
                contest_format = VNOJContestFormat(self.contest, {'LSO': True, **config})
                for participation, secondary_time in zip((self.first, self.second), expected):
                    contest_format.update_participation(participation)
                    participation.refresh_from_db()
                    self.assertEqual(
                        (participation.score, participation.cumtime, participation.tiebreaker),
                        (100, 2400, secondary_time),
                    )
                    self.assertEqual(participation.frozen_tiebreaker, secondary_time)
