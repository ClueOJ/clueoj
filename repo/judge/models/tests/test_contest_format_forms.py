from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from lxml import html

from judge.models.tests.util import create_contest, create_user


class VNOJContestFormatFormTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = create_user('vnoj_format_admin', is_superuser=True, is_staff=True)
        now = timezone.now()
        cls.contest = create_contest(
            'vnoj_format_test', authors=(user.username,), start_time=now, end_time=now + timedelta(hours=2),
            format_name='icpc', format_config={'penalty': 10},
        )
        cls.user = user

    def setUp(self):
        self.client.force_login(self.user)

    def contest_form_data(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        form, = html.fromstring(response.content).xpath('//form[.//*[@name="format_name"]]')
        clueoj_option, = form.xpath('.//select[@name="format_name"]/option[@value="vnoj"]')
        self.assertEqual(clueoj_option.text_content(), 'ClueOJ')
        initial_penalty = self.contest.format_config['penalty'] if self.contest.format_name == 'vnoj' else 5
        self.assertEqual(form.fields['vnoj_penalty'], str(initial_penalty))
        self.assertEqual(len(form.xpath('.//*[@class="contest-option-help"]/summary')), 4)
        reference, = form.xpath('.//details[@class="contest-format-reference"]')
        self.assertNotIn('open', reference.attrib)
        self.assertEqual(len(reference.xpath('.//tbody/tr')), 3)
        self.assertEqual(len(reference.xpath('.//button[@data-close-legacy-formats and @type="button"]')), 1)
        data = {}
        for name, value in form.form_values():
            data.setdefault(name, []).append(value)
        return data

    def test_site_edit_persists_vnoj_options_and_recalculates_ranking(self):
        url = reverse('contest_edit', args=[self.contest.key])
        data = self.contest_form_data(url)
        data.update(format_name='vnoj', vnoj_lso='on', vnoj_penalty='8')
        with patch('judge.views.contests.schedule_contest_rescore') as rescore:
            response = self.client.post(url, data)
        self.assertRedirects(response, self.contest.get_absolute_url(), fetch_redirect_response=False)
        self.contest.refresh_from_db()
        self.assertEqual(self.contest.format_name, 'vnoj')
        self.assertEqual(self.contest.format_config,
                         {'LSO': True, 'penalty': 8, 'score_only': False, 'secondary_tiebreaker': True})
        rescore.assert_called_once_with(self.contest)

        data = self.contest_form_data(url)
        self.assertEqual(data['vnoj_lso'], ['false', 'on'])
        data['vnoj_lso'] = 'false'
        with patch('judge.views.contests.schedule_contest_rescore') as rescore:
            response = self.client.post(url, data)
        self.assertRedirects(response, self.contest.get_absolute_url(), fetch_redirect_response=False)
        self.contest.refresh_from_db()
        self.assertEqual(self.contest.format_config,
                         {'LSO': False, 'penalty': 8, 'score_only': False, 'secondary_tiebreaker': True})
        rescore.assert_called_once_with(self.contest)

    def test_admin_saves_dedicated_fields_with_unchanged_json(self):
        self.contest.format_name = 'vnoj'
        self.contest.format_config = {'LSO': True, 'penalty': 10}
        self.contest.save()
        url = reverse('admin:judge_contest_change', args=[self.contest.pk])
        data = self.contest_form_data(url)
        data.update(format_config='{ "penalty": 10, "LSO": true }',
                    vnoj_penalty='0', vnoj_lso='false', vnoj_secondary_tiebreaker='false')
        with patch('judge.admin.contest.schedule_contest_rescore') as rescore:
            response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        self.contest.refresh_from_db()
        self.assertEqual(self.contest.format_name, 'vnoj')
        self.assertEqual(self.contest.format_config,
                         {'LSO': False, 'penalty': 0, 'score_only': False, 'secondary_tiebreaker': False})
        rescore.assert_called_once_with(self.contest)

    def test_admin_rejects_json_changes_when_switching_to_clueoj(self):
        url = reverse('admin:judge_contest_change', args=[self.contest.pk])
        data = self.contest_form_data(url)
        data.update(format_name='vnoj', format_config='{"penalty": 15}', vnoj_penalty='0')
        with patch('judge.admin.contest.schedule_contest_rescore') as rescore:
            response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)
        form = response.context_data['adminform'].form
        self.assertEqual(form.errors.as_data()['format_config'][0].code, 'clueoj_json_read_only')
        self.contest.refresh_from_db()
        self.assertEqual(self.contest.format_name, 'icpc')
        self.assertEqual(self.contest.format_config, {'penalty': 10})
        rescore.assert_not_called()

    def test_admin_can_edit_json_for_other_formats(self):
        url = reverse('admin:judge_contest_change', args=[self.contest.pk])
        data = self.contest_form_data(url)
        data['format_config'] = '{"penalty": 15}'
        with patch('judge.admin.contest.schedule_contest_rescore'):
            response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        self.contest.refresh_from_db()
        self.assertEqual(self.contest.format_config, {'penalty': 15})

    def test_score_only_keeps_saved_time_options_and_ignores_hidden_values(self):
        self.contest.format_name = 'vnoj'
        self.contest.format_config = {'LSO': True, 'penalty': 10, 'secondary_tiebreaker': False}
        self.contest.save()
        url = reverse('contest_edit', args=[self.contest.key])
        data = self.contest_form_data(url)
        data.update(vnoj_score_only='on', vnoj_lso='false', vnoj_penalty='-1', vnoj_secondary_tiebreaker='on')
        with patch('judge.views.contests.schedule_contest_rescore') as rescore:
            response = self.client.post(url, data)
        self.assertRedirects(response, self.contest.get_absolute_url(), fetch_redirect_response=False)
        self.contest.refresh_from_db()
        self.assertEqual(self.contest.format_config,
                         {'LSO': True, 'penalty': 10, 'score_only': True, 'secondary_tiebreaker': False})
        rescore.assert_called_once_with(self.contest)

    def test_penalty_validation_only_applies_to_vnoj(self):
        url = reverse('contest_edit', args=[self.contest.key])
        data = self.contest_form_data(url)
        data.update(format_name='vnoj', vnoj_penalty='-1')
        response = self.client.post(url, data)
        self.assertEqual(response.context_data['form'].errors.as_data()['vnoj_penalty'][0].code, 'min_value')

        data['format_name'] = 'icpc'
        response = self.client.post(url, data)
        self.assertRedirects(response, self.contest.get_absolute_url(), fetch_redirect_response=False)
        self.contest.refresh_from_db()
        self.assertEqual(self.contest.format_config, {'penalty': 10})

    def test_legacy_reference_lists_one_configuration_per_format(self):
        response = self.client.get(reverse('contest_edit', args=[self.contest.key]))
        self.assertEqual(response.status_code, 200)
        reference, = html.fromstring(response.content).xpath('.//details[@class="contest-format-reference"]')
        self.assertEqual(len(reference.xpath('.//thead/tr/th')), 5)
        rows = reference.xpath('.//tbody/tr')
        self.assertEqual([row.find('th').text_content() for row in rows], ['AtCoder', 'IOI (pre-2016)', 'VNOJ'])
        options = [[cell.text_content().strip() for cell in row.xpath('./td')] for row in rows]
        self.assertEqual(options, [
            ['Off', 'On', 'Use old value (5 by default)', 'Off'],
            ['On', '—', '—', '—'],
            ['Off', 'Use old value (off by default)', 'Use old value (5 by default)', 'On'],
        ])
