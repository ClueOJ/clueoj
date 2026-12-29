import json

from django.contrib.admin.models import LogEntry
from django.test import TestCase
from django.urls import reverse

from judge.models import Contest, ContestJudgingPriority
from judge.models.tests.util import create_contest, create_user


class ContestJudgingPriorityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = create_user('priority-admin', is_staff=True, is_superuser=True)
        cls.staff = create_user(
            'priority-staff', is_staff=True,
            user_permissions=('change_contest', 'view_contest', 'edit_own_contest', 'edit_all_contest', 'clone_contest'),
        )
        cls.viewer = create_user('priority-viewer', is_staff=True, user_permissions=('view_contest', 'edit_all_contest'))
        cls.contest = create_contest('priority_contest', is_visible=True, authors=(cls.superuser.username,))
        cls.regular_contest = create_contest('regular-contest', is_visible=True)

    def setUp(self):
        self.change_url = reverse('admin:judge_contest_change', args=[self.contest.pk])

    def change_priority(self, enabled):
        page = self.client.get(self.change_url)
        self.assertEqual(page.status_code, 200)
        data = {
            'key': self.contest.key, 'name': self.contest.name, 'authors': self.superuser.profile.pk,
            'start_time_0': self.contest.start_time.date(), 'start_time_1': self.contest.start_time.time(),
            'end_time_0': self.contest.end_time.date(), 'end_time_1': self.contest.end_time.time(),
            'scoreboard_visibility': self.contest.scoreboard_visibility,
            'scoreboard_cache_timeout': self.contest.scoreboard_cache_timeout,
            'format_name': self.contest.format_name, 'frozen_last_minutes': self.contest.frozen_last_minutes,
            'format_config': json.dumps(page.context['adminform'].form.instance.format_config),
            'points_precision': self.contest.points_precision, 'priority_judging': 'on' if enabled else '',
            '_save': 'Save',
        }
        for inline in page.context['inline_admin_formsets']:
            formset = inline.formset
            self.assertEqual(formset.initial_form_count(), 0)
            data[formset.add_prefix('TOTAL_FORMS')] = data[formset.add_prefix('INITIAL_FORMS')] = 0
        response = self.client.post(self.change_url, data)
        if response.status_code == 200:
            self.fail(response.context['adminform'].form.errors.as_text())
        self.assertEqual(response.status_code, 302)

    def test_only_superuser_can_enable_and_disable_priority(self):
        self.client.force_login(self.staff)
        self.change_priority(True)
        self.assertFalse(ContestJudgingPriority.objects.exists())

        self.client.force_login(self.superuser)
        self.change_priority(True)
        self.assertTrue(self.client.get(self.change_url).context['adminform'].form['priority_judging'].value())
        self.assertEqual(list(ContestJudgingPriority.objects.values_list('contest_id', flat=True)), [self.contest.pk])

        self.client.force_login(self.staff)
        self.change_priority(False)
        self.assertTrue(ContestJudgingPriority.objects.filter(contest=self.contest).exists())

        self.client.force_login(self.superuser)
        self.change_priority(False)
        self.assertFalse(ContestJudgingPriority.objects.exists())
        admin_logs = LogEntry.objects.filter(object_id=str(self.contest.pk), user=self.superuser)
        self.assertEqual(sum('Priority judging' in entry.get_change_message() for entry in admin_logs), 2)

    def test_priority_is_readonly_for_non_superusers(self):
        ContestJudgingPriority.objects.create(contest=self.contest)
        for user in (self.staff, self.viewer):
            with self.subTest(user=user):
                self.client.force_login(user)
                page = self.client.get(self.change_url)
                self.assertContains(page, 'field-priority_judging')
                self.assertNotContains(page, 'name="priority_judging"')
                self.assertIn('priority_judging', page.context['adminform'].readonly_fields)

        self.client.force_login(self.superuser)
        self.assertContains(self.client.get(self.change_url), 'name="priority_judging"')
        changelist = self.client.get(reverse('admin:judge_contest_changelist'))
        self.assertNotContains(changelist, 'enable_judging_priority')
        self.assertNotContains(changelist, 'disable_judging_priority')

    def test_cloning_a_contest_does_not_copy_priority_selection(self):
        ContestJudgingPriority.objects.create(contest=self.contest)
        self.client.force_login(self.staff)
        response = self.client.post(reverse('contest_clone', args=[self.contest.key]), {'key': 'priority_clone'})
        self.assertEqual(response.status_code, 302)
        clone = Contest.objects.get(key='priority_clone')
        self.assertFalse(ContestJudgingPriority.objects.filter(contest=clone).exists())

    def test_only_superuser_sees_the_green_badge(self):
        ContestJudgingPriority.objects.create(contest=self.contest)
        contest_list = reverse('contest_list')
        for user in (None, self.staff, self.superuser):
            with self.subTest(user=user):
                if user is not None:
                    self.client.force_login(user)
                response = self.client.get(contest_list)
                self.assertContains(response, self.contest.name)
                self.assertContains(response, self.regular_contest.name)
                if user == self.superuser:
                    self.assertContains(response, 'contest-priority-tag', count=1)
                    self.assertContains(response, 'background-color: #177245; color: #ffffff')
                else:
                    self.assertNotContains(response, 'contest-priority-tag')
