from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from lxml import html

from judge.models import (Contest, ContestParticipation, ContestPublicRankingLink, ContestSubmission,
                          Judge, Language, Submission)
from judge.models.tests.util import create_contest, create_contest_problem, create_problem, create_user
from judge.sitemap import ContestSitemap
from judge.views.contests import contest_ranking_list


@override_settings(STORAGE_CATALOG_SYNC_ENABLED=False, STREAKS_ENABLED=False)
class ContestTestingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.early = create_user('early_contestant')
        cls.regular = create_user('regular_contestant')
        cls.editor = create_user('testing_editor', user_permissions=('edit_own_contest',))
        cls.public = timezone.now().replace(microsecond=0) + timedelta(minutes=30)
        cls.opening = cls.public - timedelta(hours=1)
        cls.end = cls.public + timedelta(hours=3)
        cls.contest = create_contest(
            'scheduled_contest', name='Invitation Only Round', is_visible=True, authors=(cls.editor.username,),
            private_contestants=(cls.early.username,), testing_start_time=cls.opening, start_time=cls.public,
            end_time=cls.end, format_name='vnoj', show_submission_list=True,
        )
        cls.language, _ = Language.objects.get_or_create(key='CPP20', defaults={
            'name': 'C++20', 'common_name': 'C++', 'ace': 'c_cpp', 'pygments': 'cpp', 'extension': 'cpp',
        })
        cls.problem = create_problem('earlytask', name='Secret task', allowed_languages=('CPP20',))
        cls.cp = create_contest_problem(cls.contest, cls.problem)
        judge = Judge.objects.create(name='testing-judge', auth_key='test-key', online=True)
        judge.runtimes.add(cls.language)
        judge.problems.add(cls.problem)

    def setUp(self):
        self.client.defaults['HTTP_HOST'] = 'localhost'
        self.join_url = reverse('contest_join', args=[self.contest.key])
        self.submit_url = reverse('problem_submit', args=[self.problem.code])
        self.detail = self.contest.get_absolute_url()

    def at(self, moment):
        return patch('django.utils.timezone.now', return_value=moment)

    def join(self):
        self.assertEqual(self.client.post(self.join_url).status_code, 302)
        self.early.profile.refresh_from_db()
        return self.early.profile.current_contest

    def submit(self, participation):
        with patch.object(Submission, 'judge'):
            return self.client.post(self.submit_url, {
                'contest_participation': participation.pk,
                'language': self.language.pk, 'source': 'int main() {}',
            })

    def test_visibility_and_admission_at_each_boundary(self):
        self.client.force_login(self.early)
        with self.at(self.opening - timedelta(seconds=1)):
            self.assertNotContains(self.client.get(self.detail), self.problem.name)
            self.assertNotContains(self.client.get(reverse('contest_all_problems', args=[self.contest.key])),
                                   self.problem.name)
            self.client.post(self.join_url)
            self.assertFalse(self.contest.users.exists())
        with self.at(self.opening):
            response = self.client.get(self.detail, HTTP_ACCEPT_LANGUAGE='en')
            timing = html.fromstring(response.content).get_element_by_id('time').text_content()
            self.assertIn('Testing starts at ', timing)
            self.assertNotIn('00:00:00', timing)
            participation = self.join()
            self.assertTrue(participation.live)
            response = self.client.get(self.detail, HTTP_ACCEPT_LANGUAGE='en')
            self.assertContains(response, self.problem.name)
            self.assertContains(response, 'Testing - Official start in ')
            header = html.fromstring(response.content).get_element_by_id('contest-info')
            self.assertEqual(header.xpath('normalize-space(./a[1])'), self.contest.name)
            self.assertContains(self.client.get(self.submit_url), 'name="contest_participation"')
            self.assertContains(self.client.get(reverse('contest_ranking', args=[self.contest.key])),
                                self.early.username)
            self.assertEqual(self.submit(participation).status_code, 302)
        with self.at(self.public):
            self.assertContains(self.client.get(self.detail), 'id="contest-time-remaining"')
            self.assertEqual(self.submit(participation).status_code, 302)
            self.assertEqual(participation.submissions.count(), 2)
            self.assertEqual(self.contest.users.count(), 1)
            self.client.post(reverse('contest_leave', args=[self.contest.key]))
            self.assertEqual(self.join().pk, participation.pk)
            self.client.force_login(self.regular)
            self.assertEqual(self.client.post(self.join_url).status_code, 302)
            self.assertEqual(self.contest.users.filter(virtual=0).count(), 2)
        with self.at(self.end):
            self.assertTrue(Contest.objects.get(pk=self.contest.pk).ended)
            self.assertTrue(ContestParticipation.objects.get(pk=participation.pk).ended)
            self.client.force_login(self.early)
            self.submit(participation)
            self.assertEqual(Submission.objects.count(), 2)

    def test_hidden_everywhere_until_public(self):
        link = ContestPublicRankingLink.create_for(self.contest)
        for user in (AnonymousUser(), self.regular):
            self.assertFalse(self.contest.is_accessible_by(user))
            self.assertFalse(Contest.get_visible_contests(user).filter(pk=self.contest.pk).exists())
            self.assertFalse(self.contest.can_see_full_scoreboard(user))
        self.assertFalse(ContestSitemap().items().filter(pk=self.contest.pk).exists())
        self.assertEqual(self.client.get(link.get_absolute_url()).status_code, 404)
        self.client.force_login(self.regular)
        for url in (self.detail, '/contests/', '/contests.ics', '/api/v2/contests',
                    '/api/v2/contest/' + self.contest.key, reverse('contest_ranking', args=[self.contest.key])):
            self.assertNotIn(self.contest.name.encode(), self.client.get(url).content, url)
        self.client.post(self.join_url)
        self.assertFalse(self.contest.users.exists())
        with self.at(self.public):
            self.assertTrue(ContestSitemap().items().filter(pk=self.contest.pk).exists())
            self.assertContains(self.client.get(self.detail), self.contest.name)
            self.assertContains(self.client.get(link.get_absolute_url()), self.contest.name)
            self.assertContains(self.client.get('/api/v2/contests'), self.contest.key)

    def test_private_and_hidden_flags_are_preserved(self):
        self.contest.is_private = True
        self.contest.save()
        with self.at(self.public):
            contest = Contest.objects.get(pk=self.contest.pk)
            self.assertFalse(contest.is_accessible_by(self.regular))
            self.assertTrue(contest.is_accessible_by(self.early))
        self.contest.is_visible = False
        self.contest.save()
        self.assertFalse(self.contest.is_accessible_by(self.early))
        self.assertTrue(self.contest.is_accessible_by(self.editor))

    def test_revocation_closes_session_without_deleting_attempts(self):
        self.client.force_login(self.early)
        participation = self.join()
        self.assertEqual(self.submit(participation).status_code, 302)
        self.contest.private_contestants.clear()
        self.client.get(self.detail)
        self.early.profile.refresh_from_db()
        self.assertIsNone(self.early.profile.current_contest_id)
        self.assertEqual(participation.submissions.count(), 1)

    def test_personal_clock_and_registration(self):
        self.contest.time_limit = timedelta(minutes=10)
        self.contest.registration_start = self.public
        self.contest.registration_end = self.public + timedelta(minutes=45)
        self.contest.full_clean()
        self.contest.save()
        self.client.force_login(self.early)
        participation = self.join()
        self.assertLess(participation.real_start, self.public)
        self.assertEqual(participation.start, self.public)
        self.assertEqual(participation.end_time, self.public + self.contest.time_limit)
        self.assertFalse(participation.ended)
        self.contest.testing_start_time = self.public
        with self.assertRaises(ValidationError):
            self.contest.full_clean()

    def test_public_problem_does_not_reveal_contest_or_submissions(self):
        self.problem.is_public = True
        self.problem.save()
        self.client.force_login(self.early)
        participation = self.join()
        self.assertEqual(self.submit(participation).status_code, 302)
        sub = Submission.objects.get()
        self.client.force_login(self.regular)
        self.assertNotContains(self.client.get('/submissions/'), self.contest.name)
        self.assertNotContains(self.client.get('/api/v2/submissions'), self.early.username)
        self.assertFalse(sub.can_see_detail(self.regular))
        self.assertEqual(self.client.get(reverse('contest_all_submissions', args=[self.contest.key])).status_code, 404)
        with self.at(self.public):
            self.assertContains(self.client.get('/api/v2/submissions'), self.early.username)
        with self.at(self.end):
            self.client.force_login(self.early)
            self.assertEqual(self.submit(participation).status_code, 409)
            self.assertEqual(Submission.objects.count(), 1)

    def record(self, participation, problem, seconds, points=100):
        sub = Submission.objects.create(
            contest_object=self.contest, user=participation.user, problem=problem.problem,
            language=self.language, status='D', result='AC' if points else 'WA',
            case_points=points, case_total=100,
        )
        Submission.objects.filter(pk=sub.pk).update(date=self.public + timedelta(seconds=seconds))
        ContestSubmission.objects.create(submission=sub, participation=participation, problem=problem, points=points)
        return sub

    def test_early_and_late_scores_recompute_with_original_dates(self):
        row = ContestParticipation.objects.create(contest=self.contest, user=self.early.profile)
        second = create_contest_problem(self.contest, 'secondtask', order=2)
        self.record(row, self.cp, -500, 0)
        ac = self.record(row, self.cp, -60)
        self.record(row, second, 605)
        with self.at(self.end + timedelta(hours=1)):
            for fmt, cumulative in (('vnoj', 605 + 300), ('icpc', 10 + 20), ('default', 605), ('ultimate', 605)):
                with self.subTest(fmt=fmt):
                    Contest.objects.filter(pk=self.contest.pk).update(format_name=fmt, frozen_last_minutes=10)
                    row = ContestParticipation.objects.get(pk=row.pk)
                    row.recompute_results()
                    self.assertEqual(row.score, 200)
                    self.assertEqual(row.cumtime, cumulative)
                    self.assertEqual(row.format_data[str(self.cp.pk)]['time'], 0)
                    self.assertEqual(row.format_data[str(second.pk)]['time'], 605)
                    if fmt in ('icpc', 'vnoj'):
                        self.assertEqual(row.frozen_cumtime, cumulative)
        ac.refresh_from_db()
        self.assertEqual(ac.date, self.public - timedelta(seconds=60))

    def test_invitation_overrides_spectating_role_only_on_scheduled_contests(self):
        self.contest.testers.add(self.early.profile)
        self.client.force_login(self.early)
        with self.at(self.opening - timedelta(seconds=1)):
            self.assertNotContains(self.client.get(reverse('contest_all_problems', args=[self.contest.key])),
                                   self.problem.name)
        self.assertTrue(self.join().live)
        self.client.post(reverse('contest_leave', args=[self.contest.key]))
        with self.at(self.public):
            self.assertTrue(self.join().live)
        self.assertEqual(self.contest.users.count(), 1)

        self.contest.testing_start_time = None
        self.contest.save()
        self.assertTrue(self.contest.is_spectating_tester(self.early.profile))
        self.assertTrue(self.contest.is_accessible_by(AnonymousUser()))
        self.assertFalse(self.contest.can_join)

    def test_credit_alone_does_not_grant_access_or_prevent_live_participation(self):
        self.contest.recognized_testers.add(self.regular.profile)
        self.client.force_login(self.regular)
        with self.at(self.opening):
            self.assertFalse(self.contest.is_accessible_by(self.regular))
            self.assertNotContains(self.client.get(self.detail), self.problem.name)
            self.client.post(self.join_url)
            self.assertFalse(self.contest.users.exists())
        with self.at(self.public):
            self.assertEqual(self.client.post(self.join_url).status_code, 302)
            participation = self.contest.users.get(user=self.regular.profile)
            self.assertTrue(participation.live)
            self.assertEqual(self.submit(participation).status_code, 302)
            self.assertEqual(participation.submissions.count(), 1)
            rows, _ = contest_ranking_list(self.contest, [self.cp])
            self.assertEqual([row.id for row in rows], [self.regular.profile.pk])

    def test_summary_credits_are_independent_of_tester_access(self):
        self.contest.testing_start_time = None
        self.contest.show_short_display = True
        self.contest.is_private = True
        self.contest.save()
        credited = create_user('credited_only')
        self.contest.testers.add(self.regular.profile)
        self.contest.recognized_testers.add(credited.profile)
        self.assertFalse(self.contest.is_accessible_by(credited))
        self.assertTrue(self.contest.is_spectating_tester(self.regular.profile))
        self.assertTrue(self.contest.is_accessible_by(self.regular))
        self.client.force_login(self.regular)
        response = self.client.get(self.detail, HTTP_ACCEPT_LANGUAGE='en')
        details = html.fromstring(response.content).get_element_by_id('details')
        credits, = details.xpath('.//li[contains(., "Special thanks")]')
        self.assertIn(credited.username, credits.text_content())
        self.assertNotIn(self.regular.username, credits.text_content())

        self.contest.hide_problem_authors = True
        self.contest.save()
        self.assertNotContains(self.client.get(self.detail, HTTP_ACCEPT_LANGUAGE='en'), 'Special thanks')
        self.contest.hide_problem_authors = False
        self.contest.save()
        self.contest.recognized_testers.clear()
        self.assertNotContains(self.client.get(self.detail, HTTP_ACCEPT_LANGUAGE='en'), 'Special thanks')
        self.assertTrue(self.contest.testers.filter(pk=self.regular.profile.pk).exists())

    def test_form_round_trip_and_manual_reschedule(self):
        admin = create_user('early_admin', is_staff=True, is_superuser=True)
        self.client.force_login(admin)
        for page, target in (('contest_edit', 'judge.views.contests'),
                             ('admin:judge_contest_change', 'judge.admin.contest')):
            url = reverse(page, args=[self.contest.key if page == 'contest_edit' else self.contest.pk])
            form, = html.fromstring(self.client.get(url).content).xpath('//form[.//*[@name="format_name"]]')
            data = {}
            for name, value in form.form_values():
                data.setdefault(name, []).append(value)
            later = self.public + timedelta(minutes=5 if page == 'contest_edit' else 10)
            if page == 'contest_edit':
                self.assertIn('testing_start_time', data)
                data['start_time'] = later.strftime('%Y-%m-%d %H:%M:%S')
            else:
                self.assertIn('testing_start_time_0', data)
                self.assertTrue(form.xpath('.//select[@name="recognized_testers"]'))
                data['recognized_testers'] = [self.regular.profile.pk]
                data['start_time_0'] = later.strftime('%Y-%m-%d')
                data['start_time_1'] = later.strftime('%H:%M:%S')
            with patch(target + '.schedule_contest_rescore') as rescore:
                response = self.client.post(url, data)
            self.assertEqual(response.status_code, 302, html.fromstring(response.content).xpath(
                '//*[contains(@class,"errorlist")]//text()') if response.content else None)
            self.contest.refresh_from_db()
            self.assertEqual(self.contest.testing_start_time, self.opening)
            self.assertEqual(self.contest.start_time, later)
            self.assertTrue(self.contest.private_contestants.filter(pk=self.early.profile.pk).exists())
            rescore.assert_called_once_with(self.contest)
        self.assertEqual(list(self.contest.recognized_testers.all()), [self.regular.profile])
        self.assertFalse(self.contest.testers.exists())

    def test_first_ac_keeps_submission_order_when_early_times_tie(self):
        first = ContestParticipation.objects.create(contest=self.contest, user=self.early.profile,
                                                    real_start=self.opening)
        second = ContestParticipation.objects.create(contest=self.contest, user=self.regular.profile,
                                                     real_start=self.opening)
        self.record(first, self.cp, -200, 0)
        self.record(first, self.cp, -120)
        self.record(second, self.cp, -30)
        first.recompute_results()
        second.recompute_results()
        users, _ = contest_ranking_list(self.contest, [self.cp])
        self.assertEqual([user.id for user in users], [second.user_id, first.user_id])
        self.assertNotIn('first-solve', users[0].problem_cells[0])
        self.assertIn('first-solve', users[1].problem_cells[0])

    def test_ecoo_bonus_and_ioi_subtasks(self):
        row = ContestParticipation.objects.create(contest=self.contest, user=self.early.profile)
        ac = self.record(row, self.cp, -600)
        ac.batch_results.create(batch=1, scoring_type='sum', points=100, total=100)
        for fmt, score in (('ecoo', 146), ('ioi16', 100)):
            Contest.objects.filter(pk=self.contest.pk).update(format_name=fmt, format_config={'cumtime': True})
            row = ContestParticipation.objects.get(pk=row.pk)
            row.recompute_results()
            self.assertEqual(row.score, score)
            self.assertEqual(row.cumtime, 0)
            self.assertEqual(row.format_data[str(self.cp.pk)]['time'], 0)
