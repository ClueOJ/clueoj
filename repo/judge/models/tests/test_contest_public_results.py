from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db import close_old_connections, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from lxml import html

from judge.models import Contest, ContestProblem, Problem
from judge.models.tests.util import (create_contest, create_contest_participation, create_contest_problem,
                                     create_problem, create_user)
from judge.utils.contest_results import preload_public_problems, unrestricted_results, validate_contest_problems


class ContestResultWriteTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = create_user('settings_owner', is_superuser=True, is_staff=True)
        cls.contest = create_contest('publicrules', authors=(cls.user.username,), format_name='icpc',
                                     format_config={'penalty': 10}, start_time=timezone.now(),
                                     end_time=timezone.now() + timedelta(hours=2))
        cls.public = create_problem('open_test', is_public=True)
        cls.private = create_problem('private_test', is_public=False)
        cls.link = create_contest_problem(cls.contest, cls.public)
        cls.site = reverse('contest_edit', args=[cls.contest.key])
        cls.admin = reverse('admin:judge_contest_change', args=[cls.contest.pk])

    def setUp(self):
        self.client.force_login(self.user)

    def data(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        form, = html.fromstring(response.content).xpath('//form[.//*[@name="format_name"]]')
        data = {}
        for name, value in form.form_values():
            data.setdefault(name, []).append(value)
        return data

    def post(self, url, data, *, valid=False):
        with patch('judge.views.contests.schedule_contest_rescore') as site_rescore, \
                patch('judge.admin.contest.schedule_contest_rescore') as admin_rescore:
            response = self.client.post(url, data)
        if valid:
            self.assertEqual(response.status_code, 302, html.fromstring(response.content).xpath(
                '//*[contains(@class,"errorlist")]//text()') if response.content else None)
        else:
            self.assertContains(response, 'A contest with public problems')
            site_rescore.assert_not_called()
            admin_rescore.assert_not_called()
        return response

    def legacy(self, **flags):
        Contest.objects.filter(pk=self.contest.pk).update(**flags)

    def test_reject_enabling_and_unrelated_edits_on_both_pages(self):
        for url in (self.admin, self.site):
            data = self.data(url)
            data.update(offline_mode='on', name='rejected')
            self.post(url, data)
            for offline, hidden in ((True, False), (False, True), (True, True)):
                with self.subTest(url=url, offline=offline, hidden=hidden):
                    self.legacy(offline_mode=offline, has_hidden_subtasks=hidden)
                    data = self.data(url)
                    data.update(name='rejected')
                    self.post(url, data)
                    self.contest.refresh_from_db()
                    self.assertEqual(self.contest.name, 'publicrules')
                    self.assertEqual((self.contest.offline_mode, self.contest.has_hidden_subtasks),
                                     (offline, hidden))
            self.legacy(offline_mode=False, has_hidden_subtasks=False)

    def test_admin_hidden_only_and_no_side_effect_of_rejected_ban(self):
        person = create_user('still_playing').profile
        person.current_contest = create_contest_participation(self.contest, person)
        person.save(update_fields=['current_contest'])
        data = self.data(self.admin)
        data.update(has_hidden_subtasks='on', banned_users=[str(person.pk)])
        self.post(self.admin, data)
        person.refresh_from_db()
        self.assertIsNotNone(person.current_contest_id)
        self.assertFalse(self.contest.banned_users.exists())

    def test_site_cannot_forge_hidden_checkbox_and_save_other_changes(self):
        data = self.data(self.site)
        data.update(has_hidden_subtasks='on', name='rejected')
        self.assertContains(self.client.post(self.site, data), 'Hidden subtasks cannot be enabled')
        self.contest.refresh_from_db()
        self.assertFalse(self.contest.has_hidden_subtasks)
        self.assertEqual(self.contest.name, 'publicrules')

    def test_admin_without_inline_and_vietnamese_error(self):
        data = self.data(self.admin)
        data.update(offline_mode='on')
        with patch('judge.admin.contest.ContestAdmin.get_inline_instances', return_value=[]):
            self.post(self.admin, data)
        data = self.data(self.site)
        data.update(offline_mode='on')
        self.client.cookies['django_language'] = 'vi'
        response = self.client.post(self.site, data, HTTP_ACCEPT_LANGUAGE='vi')
        self.assertEqual(response.wsgi_request.LANGUAGE_CODE, 'vi')
        self.assertEqual(response.context_data['contest_problem_formset'].non_form_errors().as_data()[0].code,
                         'public_contest_results')
        self.contest.refresh_from_db()
        self.assertFalse(self.contest.offline_mode)

    def test_clear_both_legacy_flags_on_either_page(self):
        for url in (self.admin, self.site):
            self.legacy(offline_mode=True, has_hidden_subtasks=True)
            data = self.data(url)
            data.pop('offline_mode')
            if url == self.admin:
                data.pop('has_hidden_subtasks')
            else:
                data['disable_hidden_subtasks'] = 'on'
            self.post(url, data, valid=True)
            self.contest.refresh_from_db()
            self.assertFalse(self.contest.offline_mode or self.contest.has_hidden_subtasks)

    def test_no_public_rows_can_be_smuggled_past_formsets(self):
        other = create_contest_problem(create_contest('other'), self.private)
        for url in (self.admin, self.site):
            data = self.data(url)
            data.update(offline_mode='on')
            data['contest_problems-TOTAL_FORMS'] = data['contest_problems-INITIAL_FORMS'] = '0'
            self.post(url, data)
            data = self.data(url)
            data.update(offline_mode='on')
            data['contest_problems-0-id'] = str(other.pk)
            data['contest_problems-0-DELETE'] = 'on'
            self.assertEqual(self.client.post(url, data).status_code, 200)
            self.assertTrue(self.contest.problems.filter(pk=self.public.pk).exists())
            self.contest.refresh_from_db()
            self.assertFalse(self.contest.offline_mode)

    def test_replacing_last_public_and_adding_it_back(self):
        for url in (self.admin, self.site):
            data = self.data(url)
            data.update(offline_mode='on')
            data['contest_problems-0-problem'] = str(self.private.pk)
            self.post(url, data, valid=True)
            data = self.data(url)
            data['contest_problems-0-problem'] = str(self.public.pk)
            self.post(url, data)
            self.link.refresh_from_db()
            self.assertEqual(self.link.problem_id, self.private.pk)
            data.pop('offline_mode')
            self.post(url, data, valid=True)

    def test_delete_only_last_public_allows_offline(self):
        second = create_problem('second', is_public=True)
        create_contest_problem(self.contest, second, order=2)
        for url in (self.admin, self.site):
            data = self.data(url)
            data.update(offline_mode='on')
            data['contest_problems-0-DELETE'] = 'on'
            self.post(url, data)
        data['contest_problems-1-DELETE'] = 'on'
        self.post(url, data, valid=True)
        self.assertFalse(self.contest.problems.exists())

    def test_direct_link_and_private_publication_including_bulk(self):
        other = create_contest('restrictions', offline_mode=True)
        with self.assertRaises(ValidationError):
            create_contest_problem(other, self.public)
        create_contest_problem(other, self.private)
        create_contest_problem(self.contest, self.private, order=2)
        self.private.is_public = True
        with self.assertRaises(ValidationError):
            self.private.clean()
        with self.assertRaises(ValidationError):
            self.private.save(update_fields=['is_public'])
        another = create_problem('unlinked', is_public=False)
        selected = Problem.objects.filter(pk__in=[another.pk, self.private.pk])
        manager = admin.site._registry[Problem]
        with patch.object(manager, 'message_user') as message, patch.object(manager, '_rescore') as rescore:
            manager.make_public_and_update_publish_date(None, selected)
            message.assert_called_once()
            rescore.assert_not_called()
        self.assertFalse(selected.filter(is_public=True).exists())

    def test_cannot_clone_invalid_configuration(self):
        self.legacy(has_hidden_subtasks=True)
        response = self.client.post(reverse('contest_clone', args=[self.contest.key]), {'key': 'other_copy'})
        self.assertContains(response, 'A contest with public problems')
        self.assertFalse(Contest.objects.filter(key='other_copy').exists())

    def test_new_contest_uses_proposed_flags_and_not_a_blank_parent(self):
        url = reverse('contest_new')
        data = self.data(url)
        data.update(key='publicnew', name='Public new', start_time=self.contest.start_time.isoformat(),
                    end_time=self.contest.end_time.isoformat(), format_name='default',
                    scoreboard_visibility=Contest.SCOREBOARD_VISIBLE, frozen_last_minutes='0',
                    has_hidden_subtasks='on')
        data.update({'contest_problems-TOTAL_FORMS': '1', 'contest_problems-INITIAL_FORMS': '0',
                     'contest_problems-0-problem': str(self.public.pk), 'contest_problems-0-points': '100',
                     'contest_problems-0-order': '1'})
        self.post(url, data)
        self.assertFalse(Contest.objects.filter(key='publicnew').exists())
        data.pop('has_hidden_subtasks')
        self.post(url, data, valid=True)
        self.assertTrue(Contest.objects.filter(key='publicnew', problems=self.public).exists())

    def test_add_public_while_disabling_hidden_and_offline(self):
        self.link.delete()
        self.legacy(offline_mode=True, has_hidden_subtasks=True)
        data = self.data(self.site)
        data.update({'contest_problems-TOTAL_FORMS': '1', 'contest_problems-0-problem': str(self.public.pk),
                     'contest_problems-0-points': '100', 'contest_problems-0-order': '1'})
        self.post(self.site, data)
        data.pop('offline_mode')
        data['disable_hidden_subtasks'] = 'on'
        self.post(self.site, data, valid=True)
        self.assertTrue(self.contest.problems.filter(pk=self.public.pk).exists())


class ContestResultReadTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.public = create_problem('public_result', is_public=True)
        cls.private = create_problem('private_result')
        cls.mixed = create_contest('mixed_result', format_name='ioi16', is_visible=True)
        cls.private_only = create_contest('private_result')
        cls.empty = create_contest('empty_result')
        create_contest_problem(cls.mixed, cls.private, hidden_subtasks='1,2')
        create_contest_problem(cls.mixed, cls.public, order=2)
        create_contest_problem(cls.private_only, cls.private, hidden_subtasks='2')

    def test_read_policy_for_all_combinations_preserves_stored_flags(self):
        for offline, hidden in ((False, False), (True, False), (False, True), (True, True)):
            Contest.objects.all().update(offline_mode=offline, has_hidden_subtasks=hidden)
            allowed = set(Contest.objects.filter(unrestricted_results()).values_list('pk', flat=True))
            for contest in (self.mixed, self.private_only, self.empty):
                contest.refresh_from_db()
                private = contest != self.mixed
                self.assertEqual(contest.effective_offline_mode, offline and private)
                self.assertEqual(contest.format.has_hidden_subtasks, hidden and private)
                self.assertEqual(contest.pk in allowed, not (private and (offline or hidden)))
                self.assertEqual((contest.offline_mode, contest.has_hidden_subtasks), (offline, hidden))
            self.assertEqual(self.mixed.format.get_hidden_subtasks(), {})
            self.assertIn({2}, self.private_only.format.get_hidden_subtasks().values())

    def test_submission_page_one_lookup_for_repeated_and_distinct_contests(self):
        with self.assertNumQueries(0):
            preload_public_problems([None, self.empty, self.mixed])
            self.assertFalse(self.mixed.effective_hidden_subtasks)
        Contest.objects.all().update(offline_mode=True, has_hidden_subtasks=True)
        for count in (1, 50):
            rows = [Contest(pk=(self.private_only if i % 2 else self.mixed).pk,
                            offline_mode=True, has_hidden_subtasks=True) for i in range(count)]
            with self.assertNumQueries(1):
                preload_public_problems(rows)
                for i, row in enumerate(rows):
                    self.assertEqual(row.effective_offline_mode, bool(i % 2))
                    self.assertEqual(row.effective_hidden_subtasks, bool(i % 2))

    def test_resolver_refuses_mixed_even_for_superuser(self):
        Contest.objects.filter(pk=self.mixed.pk).update(has_hidden_subtasks=True)
        self.client.force_login(create_user('resolve_owner', is_superuser=True))
        url = reverse('resolver', args=[self.mixed.key])
        self.assertEqual(self.client.get(url, {'json': '1'}).status_code, 403)

    def test_public_ranking_and_member_ignore_offline_only_in_mixed_contest(self):
        Contest.objects.all().update(offline_mode=True, is_visible=True, scoreboard_visibility=Contest.SCOREBOARD_VISIBLE)
        mixed_url = reverse('contest_ranking', args=[self.mixed.key]) + '?raw'
        private_url = reverse('contest_ranking', args=[self.private_only.key]) + '?raw'
        for logged_in in (False, True):
            if logged_in:
                self.client.force_login(create_user('mixed_viewer'))
            self.assertContains(self.client.get(mixed_url), 'id="ranking-table"')
            self.assertNotContains(self.client.get(private_url), 'id="ranking-table"')

    def test_last_public_becoming_private_restores_legacy_masks_and_rescores_ioi(self):
        Contest.objects.filter(pk=self.mixed.pk).update(has_hidden_subtasks=True, offline_mode=True)
        self.mixed.refresh_from_db()
        self.assertFalse(self.mixed.effective_offline_mode)
        with patch('judge.tasks.contest.schedule_contest_rescore') as rescore, \
                patch('judge.utils.conservative.invalidate') as invalidate, \
                self.captureOnCommitCallbacks(execute=True):
            self.public.is_public = False
            self.public.save(update_fields=['is_public'])
            rescore.assert_not_called()
        rescore.assert_called_once_with(self.mixed)
        invalidate.assert_called_once_with(self.mixed.pk, force=True)
        self.mixed.refresh_from_db()
        self.assertTrue(self.mixed.effective_offline_mode)
        self.assertTrue(self.mixed.format.has_hidden_subtasks)
        self.assertIn({1, 2}, self.mixed.format.get_hidden_subtasks().values())


class ContestPublicationRaceTests(TransactionTestCase):
    def test_publishing_and_enabling_offline_cannot_both_commit(self):
        problem = create_problem('publish_race')
        contest = create_contest('publish_race')
        link = create_contest_problem(contest, problem)
        barrier = Barrier(2)

        def save(publish):
            close_old_connections()
            try:
                with transaction.atomic():
                    barrier.wait(timeout=10)
                    if publish:
                        problem.is_public = True
                        problem.save(update_fields=['is_public'])
                    else:
                        contest.offline_mode = True
                        validate_contest_problems(contest, [problem.pk], {link.pk: problem.pk})
                        contest.save(update_fields=['offline_mode'])
                return True
            except ValidationError:
                return False
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(save, [False, True]), [False, True])
        contest.refresh_from_db()
        problem.refresh_from_db()
        self.assertNotEqual(problem.is_public, contest.offline_mode)
