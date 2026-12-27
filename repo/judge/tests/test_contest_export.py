import json
import os
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from judge.admin.interface import SiteContentSettingsForm
from judge.contest_export import changes
from judge.contest_export.sender import Link, Sender, authorized_post
from judge.contest_export.source import Source
from judge.models import ContestSubmission, Language, SiteContentSettings, Submission, SubmissionBatchResult, \
    SubmissionTestCase
from judge.models.tests.util import create_contest, create_contest_participation, create_contest_problem, create_user
from judge.utils.contest_export import ExportConfigError, load_catalog, selection


class ContestExportTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'export.json'
        env = patch.dict(os.environ, CONTEST_EXPORT_CONFIG=str(self.path), CONTEST_EXPORT_TEST_TOKEN='test-only')
        env.start()
        self.addCleanup(env.stop)
        self.catalog = {'version': 1, 'destinations': {
            'dell': {'url': 'https://receiver.example.org/v1/events', 'token_env': 'CONTEST_EXPORT_TEST_TOKEN'},
            'lab': {'url': 'https://lab.example.org/events', 'token_env': 'CONTEST_EXPORT_TEST_TOKEN'},
        }}
        self.path.write_text(json.dumps(self.catalog))
        self.alpha = create_contest('alpha', format_name='icpc', format_config={'penalty': 10})
        self.beta = create_contest('beta', format_name='ioi16')
        self.admin_url = reverse('admin:judge_sitecontentsettings_change', args=[1])

    def post(self, key, targets, enabled=True):
        settings = SiteContentSettings.objects.get(pk=1)
        data = dict(welcome_title=settings.welcome_title, welcome_body=settings.welcome_body,
                    exam_contribution_url=settings.exam_contribution_url,
                    export_contest=key, export_destinations=targets,
                    **{'problem_pins-TOTAL_FORMS': 0, 'problem_pins-INITIAL_FORMS': 0, '_save': 'Save'})
        if enabled:
            data['export_enabled'] = 'on'
        return self.client.post(self.admin_url, data)

    def save(self, key, targets, enabled=True, expected=302):
        response = self.post(key, targets, enabled)
        self.assertEqual(response.status_code, expected)
        return selection()

    def check(self, key):
        output = StringIO()
        call_command('check_contest_export', key, stdout=output)
        self.assertNotIn('test-only', output.getvalue())
        return json.loads(output.getvalue())

    def test_catalog_cannot_enable_export(self):
        self.assertFalse(self.check('alpha')['enabled'])
        del os.environ['CONTEST_EXPORT_CONFIG']
        self.assertEqual(load_catalog(), {})
        example = Path(__file__).resolve().parents[2] / 'docs' / 'contest-export.example.json'
        self.assertEqual(set(load_catalog(example)), {'dell'})
        self.catalog['enabled'] = True
        self.path.write_text(json.dumps(self.catalog))
        with self.assertRaises(ExportConfigError):
            load_catalog(self.path)

    def test_admin_exactly_one_source_independent_destinations(self):
        self.client.force_login(create_user('expadmin', is_superuser=True, is_staff=True))
        self.assertContains(self.client.get(self.admin_url), 'Gửi dữ liệu contest')
        self.assertIsNone(self.save('', ['lab'], expected=200))
        self.assertIsNone(self.save(self.alpha.key, [], expected=200))
        self.assertIsNone(self.save(self.alpha.key, ['unknown'], expected=200))
        first = self.save(self.alpha.key, ['dell'])
        both = self.save(self.alpha.key, ['lab', 'dell'])
        self.assertEqual(first[2]['dell'], both[2]['dell'])
        self.assertEqual(set(self.check('alpha')['destinations']), {'lab', 'dell'})
        self.assertFalse(self.check('beta')['enabled'])
        other = self.save(self.beta.key, ['lab'])
        self.assertNotEqual(other[2]['lab'], both[2]['lab'])
        self.assertFalse(self.check('alpha')['enabled'])
        del os.environ['CONTEST_EXPORT_TEST_TOKEN']
        with self.assertRaises(CommandError):
            self.check('beta')
        self.assertIsNone(self.save(self.beta.key, ['lab'], enabled=False))
        self.assertIsNone(self.save(self.alpha.key, ['dell'], expected=200))

    def test_contest_input_never_lists_contests(self):
        settings = SiteContentSettings.objects.get(pk=1)
        with self.assertNumQueries(0):
            field = str(SiteContentSettingsForm(instance=settings)['export_contest'])
        self.assertIn('type="text"', field)
        self.assertNotIn('<select', field)
        settings.export_contest_id = self.alpha.pk
        with CaptureQueriesContext(connection) as queries:
            field = str(SiteContentSettingsForm(instance=settings)['export_contest'])
        self.assertEqual(len(queries), 1)
        self.assertIn(' WHERE ', queries[0]['sql'])
        self.assertIn('value="alpha"', field)
        self.assertNotIn(self.beta.key, field)

    def test_contest_key_validation_preserves_active_export(self):
        self.client.force_login(create_user('keyadmin', is_superuser=True, is_staff=True))
        active = self.save('  alpha  ', ['dell'])
        self.assertEqual(active[:2], (self.alpha.pk, 'alpha'))
        self.assertContains(self.client.get(self.admin_url), 'value="alpha"')
        self.assertEqual(self.save('alpha', ['dell']), active)
        for key in ('missing_contest', str(self.beta.pk), '   ', 'x' * 33):
            with self.subTest(key=key):
                response = self.post(key, ['lab'])
                self.assertEqual(response.status_code, 200)
                form = response.context['adminform'].form
                self.assertEqual(len(form.errors['export_contest']), 1)
                self.assertEqual(form['export_contest'].value(), key)
                self.assertEqual(selection(), active)
        self.assertIsNone(self.save('', [], enabled=False))
        self.assertIsNone(SiteContentSettings.objects.get(pk=1).export_contest_id)

    def test_reject_ambiguous_or_unsafe_config(self):
        self.path.write_text('{"version":1,"version":1,"destinations":{}}')
        with self.assertRaisesRegex(ExportConfigError, 'Duplicate'):
            load_catalog()
        for url in ('http://test-only.example.org/', 'https://test-only@a.example.org',
                    'https://a.example.org/?key=test-only', 'https://a.example.org/#test-only',
                    'https://a.example.org:99999/', 'https://a.example.org/\nx', '//example.org', None):
            with self.subTest(url=url):
                self.catalog['destinations']['dell']['url'] = url
                self.path.write_text(json.dumps(self.catalog))
                with self.assertRaises(ExportConfigError) as exc:
                    load_catalog()
                self.assertNotIn('test-only', str(exc.exception))

    def test_post_commit_and_redis_failure(self):
        with patch.object(changes, 'client') as client:
            client.return_value.eval.side_effect = OSError()
            with self.assertLogs('judge.contest_export.changes', level='WARNING'):
                with self.captureOnCommitCallbacks(execute=True):
                    changes.mark(self.alpha.pk, 's:12')
                    client.assert_not_called()
            client.return_value.eval.assert_called_once()

    def test_no_notification_without_catalog(self):
        del os.environ['CONTEST_EXPORT_CONFIG']
        with patch.object(changes, 'client') as client, self.captureOnCommitCallbacks(execute=True) as callbacks:
            changes.mark(self.alpha.pk, 's:12')
        self.assertEqual(callbacks, [])
        client.assert_not_called()

    def test_projection_partial_batch_private_problem_rejudge_delete(self):
        c = self.alpha
        cp = create_contest_problem(c, 'private', points=1)
        who = create_contest_participation(c, 'player')
        create_contest_participation(c, 'hidden', virtual=-1)
        language = Language.objects.create(key='RANK', name='Rank', short_name='Rank', common_name='Rank')
        sub = Submission.objects.create(user=who.user, language=language, problem=cp.problem, status='D',
                                        result='WA', points=99, case_points=60, case_total=100, error='secret')
        cs = ContestSubmission.objects.create(submission=sub, participation=who, problem=cp, points=.6)
        SubmissionBatchResult.objects.create(submission=sub, batch=1, points=60, total=100, scoring_type='min')
        for i, verdict in enumerate(('AC', 'WA', 'TLE')):
            SubmissionTestCase.objects.create(submission=sub, case=i+1, status=verdict, batch=1,
                                              feedback='secret', points=20, total=30)
        source = Source(c.pk)
        snapshot = source.refresh([])
        self.assertNotIn('secret', json.dumps(snapshot))
        self.assertEqual(len(snapshot), 4)
        self.assertEqual(source.rows['contest', c.pk]['format_config'], {'penalty': 10})
        self.assertEqual(source.rows['problem', cp.pk]['code'], cp.problem.code)
        self.assertEqual(source.rows['participation', who.pk]['rating_css_class'], who.user.css_class)
        data = source.rows['submission', sub.pk]
        self.assertEqual(data['contest_points'], .6)
        self.assertEqual(data['batches'], [dict(id=1, mode='min', points=60, total=100, verdict='WA')])
        self.assertEqual(source.refresh(['refresh']), [])
        SubmissionBatchResult.objects.filter(submission=sub).delete()
        updated, = source.refresh([f's:{sub.pk}'])
        self.assertEqual(updated['data']['batch_source'], 'legacy_sum')
        self.assertEqual(updated['data']['batches'][0]['total'], 90)
        Submission.objects.filter(pk=sub.pk).update(status='CE', result='CE')
        ContestSubmission.objects.filter(pk=cs.pk).update(points=0)
        updated, = source.refresh([f's:{sub.pk}'])
        self.assertEqual((updated['data']['contest_points'], updated['data']['batches']), (0, []))
        cs.delete()
        self.assertEqual(source.refresh([f's:{sub.pk}']), [dict(entity='submission', id=sub.pk, op='delete')])
        who.is_disqualified = True
        who.save()
        person, = source.refresh([f'p:{who.pk}'])
        self.assertTrue(person['data']['is_disqualified'])
        late = create_contest_participation(c, 'late')
        new, = source.refresh([f'p:{late.pk}'])
        self.assertEqual(new['data']['username'], 'late')

    def test_off_and_switch_cancel_retry_without_network(self):
        # DB lifecycle belongs to the worker thread in production.
        catalog = load_catalog()
        link = Link((self.alpha.pk, self.alpha.key), catalog['dell'], 'old', 'test-only')
        with patch('judge.contest_export.sender.connections'), \
                patch('judge.contest_export.sender.close_old_connections'), \
                patch('requests.Session') as session:
            self.assertIsNone(authorized_post(link, b''))
            SiteContentSettings.objects.update(export_enabled=True, export_contest=self.beta,
                                               export_destinations={'dell': 'old'})
            self.assertIsNone(authorized_post(link, b''))
            SiteContentSettings.objects.update(export_contest=self.alpha, export_destinations={'dell': 'new'})
            self.assertIsNone(authorized_post(link, b''))
            session.assert_not_called()

    def test_isolated_delivery_and_pending_during_snapshot(self):
        sender = Sender()
        catalog = load_catalog()
        target = (self.alpha.pk, self.alpha.key, {'dell': 'one', 'lab': 'two'})
        sender.configure(target, catalog)
        a, b = sender.links.values()
        hello = a.prepare(0)
        self.assertEqual(a.prepare(5), hello)
        b.prepare(0)
        b.acknowledge({'stream_id': 'lab', 'seq': 0}, {('contest', 1): {}}, 0)
        update = dict(entity='submission', id=12, op='delete')
        b.stage([update, update])
        for seq, kind in enumerate(['snapshot.begin', 'snapshot.chunk', 'snapshot.end', 'delta', 'ready'], 1):
            body = json.loads(b.prepare(0))
            self.assertEqual(body['type'], kind)
            if kind == 'delta':
                self.assertEqual(body['records'], [update])
            b.acknowledge({'stream_id': 'lab', 'seq': seq}, {}, 0)
        self.assertIsNone(b.prepare(1))
        self.assertEqual(json.loads(b.prepare(10))['type'], 'heartbeat')
        sender.configure((*target[:2], {'lab': 'two'}), catalog)
        self.assertEqual(sender.links, {'lab': b})
        sender.configure(None, {})
        self.assertFalse(sender.links)

    def test_large_catchup_is_split_before_ready_and_retries_keep_the_same_body(self):
        link = Link((self.alpha.pk, self.alpha.key), load_catalog()['dell'], 'one', 'test-only')
        link.prepare(0)
        link.acknowledge({'stream_id': 'test', 'seq': 0}, {}, 0)
        updates = [dict(entity='submission', id=i, op='delete') for i in range(501)]
        link.stage(updates)
        delivered = []
        for seq in range(1, 12):
            raw = link.prepare(0)
            self.assertEqual(link.prepare(1), raw)
            packet = json.loads(raw)
            self.assertEqual(packet['seq'], seq)
            if packet['type'] == 'delta':
                self.assertLessEqual(len(packet['records']), 200)
                delivered.extend(packet['records'])
            link.acknowledge({'stream_id': 'test', 'seq': seq}, {}, 1)
            if packet['type'] == 'ready':
                break
        else:
            self.fail('Snapshot did not finish')
        self.assertEqual(delivered, updates)
        self.assertIsNone(link.prepare(2))
