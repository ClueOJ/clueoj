import io
import json
import shutil
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import yaml
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.core.signing import dumps
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from judge.models import (ExternalJudgeConfig, ExternalProblem, Language, MCPAction, MCPRequestLog, MCPToken,
                          Problem, ProblemData, ProblemInvocation, Submission, SubmissionTestCase,
                          problem_data_storage)
from judge.models.tests.util import (create_organization, create_problem, create_problem_group, create_problem_type,
                                     create_user)
from judge.utils.mcp import issue_token, secret_digest


@override_settings(STORAGE_PLATFORM_ENABLED=False, STORAGE_ENSURE_READY_ENABLED=False,
                   STORAGE_CATALOG_SYNC_ENABLED=False, REMOTE_JUDGING_ENABLED=False, STREAKS_ENABLED=False)
class AuthoringAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        create_problem_group('Uncategorized')
        cls.actor = create_user(username='authoring_admin', is_superuser=True)
        cls.other_superuser = create_user(username='authoring_curator', is_superuser=True, is_active=False)
        cls.staff = create_user(username='authoring_staff', is_staff=True)
        cls.language = Language.get_python3()
        cls.language.ace = 'python'
        cls.language.save(update_fields=['ace'])

    def setUp(self):
        sources = tempfile.TemporaryDirectory()
        self.addCleanup(sources.cleanup)
        override = override_settings(DMOJ_INVOCATION_SOURCE_ROOT=sources.name)
        override.enable()
        self.addCleanup(override.disable)
        self.token = MCPToken(name='Full test token', owner=self.actor, scopes=list(MCPAction.values))
        self.secret = issue_token(self.token)
        self.client = Client(enforce_csrf_checks=True, HTTP_X_CLUEOJ_AUTHORING_TOKEN=self.secret)
        self.code = 'authoring_' + uuid.uuid4().hex[:16]
        self.folder = Path(problem_data_storage.path(self.code))
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.draft = {'code': self.code, 'name': 'A draft', 'description': 'Print the input.',
                      'languages': [self.language.key]}

    def post_json(self, endpoint, payload, args=()):
        return self.client.post(reverse(endpoint, args=args), payload, content_type='application/json')

    def create(self):
        response = self.post_json('authoring_create_draft', self.draft)
        self.assertEqual(response.status_code, 201, response.content)
        return Problem.objects.get(code=self.code)

    def patch_metadata(self, payload):
        return self.client.patch(reverse('authoring_update_draft', args=[self.code]), payload,
                                 content_type='application/json')

    def upload_tests(self, *, first_weight=1, extra_path=None, **extra):
        buffer = io.BytesIO()
        with ZipFile(buffer, 'w') as archive:
            for name in ('first', 'second'):
                archive.writestr(name + '.in', '1\n')
                archive.writestr(name + '.out', '1\n')
            if extra_path:
                archive.writestr(extra_path, 'invalid')
        archive = SimpleUploadedFile('cases.zip', buffer.getvalue(), 'application/zip')
        groups = [
            {'mode': 'sum', 'points': 30,
             'tests': [{'input': 'first.in', 'output': 'first.out', 'weight': first_weight}]},
            {'mode': 'min', 'points': 70, 'tests': [{'input': 'second.in', 'output': 'second.out'}]},
        ]
        with patch('judge.utils.test_data_lock.abort_test_submissions'):
            return self.client.post(reverse('authoring_apply_tests', args=[self.code]),
                                    {'test_archive': archive, 'groups': json.dumps(groups), **extra})

    def upload_solution(self, filename, content=b'int main() {}\n', **fields):
        return self.client.post(reverse('authoring_submit_solution', args=[self.code]),
                                {'source': SimpleUploadedFile(filename, content), **fields})

    def test_submit_cpp_and_python_and_read_result(self):
        problem = self.create()
        cpp = Language.objects.create(key='CPP20', name='C++20', ace='c_cpp')
        pypy = Language.objects.create(key='PYPY3', name='PyPy3', ace='python')
        problem.allowed_languages.add(cpp, pypy)
        self.assertEqual(self.upload_tests().status_code, 200)
        for filename, source, language, public in (
                ('solve.CPP', 'int main() {}\n', cpp, True), ('solve.py', 'print(42)\n', pypy, False)):
            Problem.objects.filter(pk=problem.pk).update(is_public=public)
            with patch.object(Submission, 'judge', autospec=True) as judge, self.captureOnCommitCallbacks(execute=True):
                response = self.upload_solution(filename, source.encode())
                self.assertEqual(response.status_code, 202, response.content)
            data = response.json()
            self.assertEqual((data['language'], data['status'], data['done']), (language.key, 'QU', False))
            submission = Submission.objects.get(pk=data['submission_id'])
            self.assertEqual(submission.source.source, source)
            self.assertEqual(submission.user.user, self.actor)
            self.assertIsNone(submission.contest_object_id)
            judge.assert_called_once_with(submission, force_judge=True)

            Submission.objects.filter(pk=submission.pk).update(status='D', result='AC', points=10, time=0.03,
                                                               memory=2048, case_points=10, case_total=10)
            url = reverse('authoring_submission_result', args=[self.code, submission.pk])
            for _ in range(2):
                result = self.client.get(url)
                self.assertEqual(result.status_code, 200, result.content)
                self.assertEqual(result.json(), {**data, 'status': 'D', 'done': True, 'result': 'AC',
                                                 'points': 10, 'time': 0.03, 'memory': 2048,
                                                 'case_points': 10, 'case_total': 10})
            upload_log = MCPRequestLog.objects.get(action=MCPAction.SUBMIT_SOLUTION, submission_id=submission.pk)
            self.assertEqual(upload_log.status_code, 202)
            row = MCPRequestLog.objects.get(action=MCPAction.READ_SUBMISSION, submission_id=submission.pk)
            self.assertEqual(row.request_count, 2)

    def test_submission_idempotency_and_scope(self):
        problem = self.create()
        cpp = Language.objects.create(key='CPP20', name='C++20', ace='c_cpp')
        problem.allowed_languages.add(cpp)
        self.assertEqual(self.upload_tests().status_code, 200)
        request_key = str(uuid.uuid4())
        self.token.scopes = [MCPAction.SUBMIT_SOLUTION]
        self.token.save(update_fields=['scopes'])
        with patch.object(Submission, 'judge') as judge, self.captureOnCommitCallbacks(execute=True):
            first = self.upload_solution('solve.cpp', request_key=request_key)
            self.assertEqual(first.status_code, 202, first.content)
            retry = self.upload_solution('solve.cpp', request_key=request_key)
            self.assertEqual(retry.json(), first.json())
            change = self.upload_solution('solve.cpp', b'int main() {return 1;}\n', request_key=request_key)
            self.assertEqual(change.status_code, 409, change.content)
        judge.assert_called_once()
        submission_id = first.json()['submission_id']
        url = reverse('authoring_submission_result', args=[self.code, submission_id])
        self.assertEqual(self.client.get(url).status_code, 403)

        self.token.scopes = [MCPAction.READ_SUBMISSION]
        self.token.save(update_fields=['scopes'])
        self.assertEqual(self.upload_solution('solve.cpp').status_code, 403)
        other_admin = create_user(username='other_submitter', is_superuser=True)
        secret = issue_token(MCPToken(name='Other account', owner=other_admin, scopes=self.token.scopes))
        self.assertEqual(self.client.get(url, {'detail': 'cases'}, HTTP_X_CLUEOJ_AUTHORING_TOKEN=secret).status_code,
                         404)
        web_submission = Submission.objects.create(user=self.actor.profile, problem=problem, language=cpp)
        web_url = reverse('authoring_submission_result', args=[self.code, web_submission.pk])
        self.assertEqual(self.client.get(web_url).status_code, 404)
        self.assertEqual(self.client.get(url).status_code, 200)
        Problem.objects.filter(pk=problem.pk).update(is_organization_private=True)
        self.assertEqual(self.client.get(url, {'detail': 'subtasks'}).status_code, 404)
        self.token.revoked_at = timezone.now()
        self.token.save(update_fields=['revoked_at'])
        self.assertEqual(self.client.get(url).status_code, 401)

    def test_submission_result_pages_use_stored_scores_and_case_outcomes(self):
        problem = self.create()
        cpp = Language.objects.create(key='CPP20', name='C++20', ace='c_cpp')
        problem.allowed_languages.add(cpp)
        self.assertEqual(self.upload_tests().status_code, 200)
        response = self.upload_solution('solve.cpp')
        self.assertEqual(response.status_code, 202, response.content)
        submission = Submission.objects.get(pk=response.json()['submission_id'])
        url = reverse('authoring_submission_result', args=[self.code, submission.pk])

        empty = self.client.get(url, {'detail': 'subtasks'}).json()
        self.assertFalse(empty['done'])
        self.assertEqual(empty['subtasks'], [])
        self.assertIsNone(empty['next_offset'])
        SubmissionTestCase.objects.bulk_create([
            SubmissionTestCase(submission=submission, case=number, batch=batch, status=status, points=points,
                               total=total, time=0.025, memory=4096, output='hidden output', feedback='hidden feedback')
            for number, batch, status, points, total in (
                (1, None, 'AC', 5, 5), (2, 1, 'AC', 20, 20), (3, 1, 'AC', 5, 10),
                (4, 2, 'AC', 30, 30), (5, 2, 'WA', 0, 20), (6, 2, 'SC', 0, 15),
            )
        ])
        submission.batch_results.create(batch=0, scoring_type='sum', points=5, total=5)
        submission.batch_results.create(batch=1, scoring_type='sum', points=25, total=30)
        submission.batch_results.create(batch=2, scoring_type='min', points=0, total=65)
        Submission.objects.filter(pk=submission.pk).update(status='D', result='WA', points=3,
                                                           case_points=30, case_total=100)

        first = self.client.get(url, {'detail': 'subtasks', 'limit': 1}).json()
        self.assertEqual((first['total_count'], first['next_offset'], first['done']), (2, 1, True))
        self.assertEqual(first['subtasks'], [
            {'batch_id': 1, 'scoring_type': 'sum', 'points': 25, 'total': 30, 'case_count': 2, 'result': 'PAC'},
        ])
        second = self.client.get(url, {'detail': 'subtasks', 'offset': 1, 'limit': 1}).json()
        self.assertIsNone(second['next_offset'])
        self.assertEqual(second['subtasks'], [
            {'batch_id': 2, 'scoring_type': 'min', 'points': 0, 'total': 65, 'case_count': 3, 'result': 'WA'},
        ])

        page = self.client.get(url, {'detail': 'cases', 'batch_id': 2, 'offset': 1, 'limit': 1}).json()
        self.assertEqual((page['total_count'], page['next_offset']), (3, 2))
        self.assertEqual(page['cases'], [{'case_id': 5, 'batch_id': 2, 'status': 'WA', 'points': 0,
                                          'total': 20, 'time': 0.025, 'memory': 4096}])
        standalone = self.client.get(url, {'detail': 'cases', 'batch_id': 0}).json()
        self.assertEqual([(case['case_id'], case['batch_id']) for case in standalone['cases']], [(1, 0)])
        all_cases = self.client.get(url, {'detail': 'cases'}).json()
        self.assertEqual([case['case_id'] for case in all_cases['cases']], [1, 2, 3, 4, 5, 6])
        self.assertEqual(all_cases['cases'][-1]['status'], 'SC')
        past_end = self.client.get(url, {'detail': 'cases', 'offset': 100}).json()
        self.assertEqual((past_end['cases'], past_end['next_offset']), ([], None))
        for params in ({'detail': 'bad'}, {'detail': 'cases', 'limit': 201}, {'detail': 'subtasks', 'offset': -1},
                       {'detail': 'cases', 'batch_id': -1}, {'detail': 'subtasks', 'batch_id': 1}):
            with self.subTest(params=params):
                self.assertEqual(self.client.get(url, params).status_code, 400)

    def test_submit_to_mirror_and_external_problem(self):
        mirror = self.create()
        root = create_problem('mcp_submission_root')
        cpp = Language.objects.create(key='CPP20', name='C++20', ace='c_cpp')
        mirror.allowed_languages.add(cpp)
        Problem.objects.filter(pk__in=(mirror.pk, root.pk)).update(is_locked=True)
        Problem.objects.filter(pk=mirror.pk).update(mirror_of=root)
        with patch.object(Submission, 'judge') as judge, self.captureOnCommitCallbacks(execute=True):
            response = self.upload_solution('solve.cpp')
            self.assertEqual(response.status_code, 202, response.content)
        submission = Submission.objects.get(pk=response.json()['submission_id'])
        self.assertEqual(submission.problem_id, mirror.id)
        judge.assert_called_once()

        Problem.objects.filter(pk=mirror.pk).update(mirror_of=None)
        config = ExternalJudgeConfig.objects.create(name='Local fixture', base_url='https://example.invalid')
        ExternalProblem.objects.create(problem=mirror, config=config, oj='test', external_problem_id='1',
                                       language_mappings=[{'clueoj_key': 'CPP20', 'vjudge_id': 'gnu20'}])
        with self.captureOnCommitCallbacks() as admission:
            response = self.upload_solution('solve.cpp')
        self.assertEqual(response.status_code, 202, response.content)
        with patch('judge.external_judge.schedule_external_submission') as schedule, \
                self.captureOnCommitCallbacks(execute=True):
            for callback in admission:
                callback()
        self.assertEqual(schedule.call_args.args[0].language.key, 'CPP20')

    def test_submission_rejects_bad_uploads_and_private_or_unready_problems(self):
        problem = self.create()
        cpp = Language.objects.create(key='CPP20', name='C++20', ace='c_cpp')
        no_language = self.upload_solution('solve.cpp')
        self.assertEqual(no_language.status_code, 400, no_language.content)
        problem.allowed_languages.add(cpp)
        for filename, content, status in (('solve.js', b'0', 400), ('solve.cpp', b'\xff', 400),
                                          ('solve.cpp', b' \n', 400), ('solve.cpp', b'a' * 65537, 413)):
            response = self.upload_solution(filename, content)
            self.assertEqual(response.status_code, status, response.content)
        Problem.objects.filter(pk=problem.pk).update(is_organization_private=True)
        denied = self.upload_solution('solve.cpp')
        self.assertEqual(denied.status_code, 404, denied.content)
        Problem.objects.filter(pk=problem.pk).update(is_organization_private=False, is_locked=False)
        locked = self.upload_solution('solve.cpp')
        self.assertEqual(locked.status_code, 409, locked.content)
        self.assertFalse(Submission.objects.filter(problem=problem).exists())

    def test_scoped_token_ignores_session_and_rechecks_permissions(self):
        url = reverse('authoring_create_draft')
        session_client = Client()
        session_client.force_login(self.actor)
        self.assertEqual(session_client.post(url, self.draft, content_type='application/json').status_code, 401)
        for account in (self.staff, self.other_superuser):
            secret = issue_token(MCPToken(name='Previously issued token', owner=account,
                                          scopes=[MCPAction.CREATE_DRAFT]))
            response = self.client.post(url, self.draft, content_type='application/json',
                                        HTTP_X_CLUEOJ_AUTHORING_TOKEN=secret)
            self.assertEqual(response.status_code, 403)
        self.token.expires_at = timezone.now()
        self.token.save(update_fields=['expires_at'])
        self.assertEqual(self.post_json('authoring_create_draft', self.draft).status_code, 401)
        response = self.client.post(url, self.draft, content_type='application/json',
                                    HTTP_X_CLUEOJ_AUTHORING_TOKEN=dumps(self.actor.pk, salt='clueoj.authoring.v1'))
        self.assertEqual(response.status_code, 401)
        self.assertFalse(Problem.objects.filter(code=self.code).exists())

    def test_token_command_issues_only_for_an_active_superuser(self):
        stdout = io.StringIO()
        call_command('generate_authoring_token', self.actor.username, '--name', 'CLI test',
                     '--scope', 'create_draft', stdout=stdout)
        response = self.client.post(reverse('authoring_create_draft'), self.draft, content_type='application/json',
                                    HTTP_X_CLUEOJ_AUTHORING_TOKEN=stdout.getvalue().strip())
        self.assertEqual(response.status_code, 201)
        token = MCPToken.objects.get(name='CLI test')
        self.assertEqual(token.secret_digest, secret_digest(stdout.getvalue().strip()))
        self.assertEqual(token.scopes, [MCPAction.CREATE_DRAFT])
        for account in (self.staff, self.other_superuser):
            with self.assertRaises(CommandError):
                call_command('generate_authoring_token', account.username, stdout=io.StringIO())

    def test_only_creates_private_drafts_with_every_superuser_as_curator(self):
        response = self.post_json('authoring_create_draft', {**self.draft, 'is_public': True})
        self.assertEqual(response.status_code, 400)
        problem = self.create()
        self.assertFalse(problem.is_public)
        self.assertFalse(problem.organizations.exists())
        self.assertFalse(problem.is_organization_private)
        self.assertCountEqual(problem.curators.values_list('user__username', flat=True),
                              [self.actor.username, self.other_superuser.username])
        self.assertEqual(self.post_json('authoring_create_draft', self.draft).status_code, 409)

    def test_draft_memory_limit_in_kib(self):
        self.draft['memory_limit'] = 1536 * 1024 + 1
        response = self.post_json('authoring_create_draft', self.draft)
        self.assertEqual(response.status_code, 400, response.content)
        self.draft['memory_limit'] = 1536 * 1024
        self.assertEqual(self.create().memory_limit, 1536 * 1024)

    def test_upload_image_uses_internal_martor_storage(self):
        url = reverse('authoring_upload_image')
        self.token.scopes = [MCPAction.UPLOAD_IMAGE]
        self.token.save(update_fields=['scopes'])
        image = io.BytesIO()
        Image.new('RGB', (2, 2)).save(image, format='PNG')
        with tempfile.TemporaryDirectory() as media, self.settings(
                MEDIA_ROOT=media, MARTOR_UPLOAD_URL_PREFIX='/martor', MARTOR_UPLOAD_MEDIA_DIR='martor'):
            response = self.client.post(url, {'image': SimpleUploadedFile('figure.png', image.getvalue(), 'image/png')})
            self.assertEqual(response.status_code, 201, response.content)
            link = response.json()['url']
            self.assertRegex(link, r'^/martor/[a-f0-9-]{36}\.png$')
            self.assertEqual((Path(media) / link.lstrip('/')).read_bytes(), image.getvalue())
        self.assertTrue(MCPRequestLog.objects.filter(token=self.token, action=MCPAction.UPLOAD_IMAGE,
                                                     status_code=201, problem_code='').exists())

    def test_upload_image_checks_scope_and_rejects_invalid_files(self):
        url = reverse('authoring_upload_image')
        self.token.scopes = [MCPAction.READ_DRAFT]
        self.token.save(update_fields=['scopes'])
        response = self.client.post(url)
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(response.json()['error']['code'], 'scope_required')
        secret = issue_token(MCPToken(name='Staff image token', owner=self.staff, scopes=[MCPAction.UPLOAD_IMAGE]))
        response = self.client.post(url, HTTP_X_CLUEOJ_AUTHORING_TOKEN=secret)
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(response.json()['error']['code'], 'superuser_required')
        self.token.scopes = [MCPAction.UPLOAD_IMAGE]
        self.token.save(update_fields=['scopes'])
        with tempfile.TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media):
            response = self.client.post(url, {'image': SimpleUploadedFile('fake.png', b'not an image')})
            self.assertEqual(response.status_code, 400, response.content)
            response = self.client.post(url, {'image': [SimpleUploadedFile('a.png', b'a'),
                                                        SimpleUploadedFile('b.png', b'b')]})
            self.assertEqual(response.status_code, 400, response.content)
            with patch('judge.views.api.authoring.IMAGE_UPLOAD_MAX_SIZE', 1):
                response = self.client.post(url, {'image': SimpleUploadedFile('figure.png', b'12')})
            self.assertEqual(response.status_code, 413, response.content)
            self.assertFalse(list(Path(media).iterdir()))

    def test_lookup_and_create_with_classification(self):
        group = create_problem_group('practice', full_name='Practice')
        first = create_problem_type('graph', full_name='Graph')
        second = create_problem_type('tree', full_name='Tree')
        response = self.client.get(reverse('authoring_list_taxonomy'))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn({'id': group.pk, 'name': 'practice', 'full_name': 'Practice'}, response.json()['groups'])
        self.assertIn({'id': first.pk, 'name': 'graph', 'full_name': 'Graph'}, response.json()['types'])
        data = {**self.draft, 'group_id': group.pk, 'type_ids': [first.pk, second.pk], 'points': 12.5}
        created = self.post_json('authoring_create_draft', data)
        self.assertEqual(created.status_code, 201, created.content)
        read = self.client.get(reverse('authoring_get_draft', args=[self.code])).json()
        for result in (created.json(), read):
            self.assertEqual(result['group_id'], group.pk)
            self.assertCountEqual(result['type_ids'], [first.pk, second.pk])
            self.assertEqual(result['points'], 12.5)

    def test_update_classification_and_points_with_normal_rescore(self):
        default_type = create_problem_type('uncategorized')
        problem = self.create()
        self.assertEqual(list(problem.types.values_list('pk', flat=True)), [default_type.pk])
        applied = self.upload_tests()
        self.assertEqual(applied.status_code, 200, applied.content)
        group = create_problem_group('practice')
        problem_type = create_problem_type('graph')
        with patch.object(Problem, '_rescore', autospec=True) as rescore:
            response = self.patch_metadata({'group_id': group.pk, 'type_ids': [problem_type.pk], 'points': 27.5})
            self.assertEqual(response.status_code, 200, response.content)
            repeat = self.patch_metadata({'points': 27.5})
            self.assertEqual(repeat.status_code, 200, repeat.content)
        rescore.assert_called_once()
        self.assertEqual(rescore.call_args.args[0].pk, problem.pk)
        cleared = self.patch_metadata({'type_ids': []})
        self.assertEqual(cleared.status_code, 200, cleared.content)
        problem.refresh_from_db()
        self.assertEqual(cleared.json()['type_ids'], [])
        self.assertEqual(problem.points, 27.5)
        self.assertEqual(problem.group_id, group.pk)
        self.assertEqual(problem.description, self.draft['description'])
        self.assertFalse(problem.is_public)
        self.assertFalse(problem.organizations.exists())
        self.assertTrue(problem.is_locked)
        self.assertEqual(self.client.get(reverse('authoring_get_draft', args=[self.code])).json()['test_data'],
                         applied.json())
        self.assertTrue(MCPRequestLog.objects.filter(token=self.token, action=MCPAction.UPDATE_DRAFT,
                                                     problem_code=self.code, status_code=200).exists())

    def test_invalid_metadata_leaves_the_entire_draft_unchanged(self):
        problem = self.create()
        original_group = problem.group_id
        group = create_problem_group('practice')
        for changes in ({'group_id': group.pk, 'type_ids': [2147483647]},
                        {'group_id': 2147483647}, {'group_id': True},
                        {'points': 201}, {'points': 10 ** 310}, {'points': float('inf')},
                        {'points': '25'}, {'points': True}, {'is_public': True}, {}):
            with self.subTest(changes=changes):
                response = self.patch_metadata(changes)
                self.assertEqual(response.status_code, 400, response.content)
        problem.refresh_from_db()
        self.assertEqual(problem.group_id, original_group)
        self.assertEqual(problem.points, 10)
        self.assertFalse(problem.is_public)

    def test_update_and_read_existing_draft_statement(self):
        problem = create_problem(self.code, name='Existing draft', description='Original statement.', is_public=False)
        self.token.scopes = [MCPAction.READ_DRAFT, MCPAction.UPDATE_DRAFT]
        self.token.save(update_fields=['scopes'])
        url = reverse('authoring_get_draft', args=[self.code])
        updates = {'name': 'Tổng hai số', 'description': '    a + b\n\nIn tổng của hai số.',
                   'pdf_url': '/pdf/baitoan.pdf'}
        response = self.patch_metadata(updates)
        self.assertEqual(response.status_code, 200, response.content)
        for result in (response.json(), self.client.get(url).json()):
            self.assertEqual({key: result[key] for key in updates}, updates)
            self.assertNotIn('show_statement', result)
        problem.refresh_from_db()
        self.assertEqual(problem.name, updates['name'])
        self.assertEqual(problem.description, updates['description'])
        self.assertEqual(problem.pdf_url, updates['pdf_url'])
        self.assertFalse(problem.is_public)
        self.assertFalse(problem.is_organization_private)
        self.assertFalse(problem.organizations.exists())
        external = self.patch_metadata({'pdf_url': 'https://example.org/statement.pdf'})
        self.assertEqual(external.status_code, 200, external.content)
        self.assertEqual(external.json()['pdf_url'], 'https://example.org/statement.pdf')
        self.assertEqual(external.json()['description'], updates['description'])
        cleared = self.patch_metadata({'description': '', 'pdf_url': ''})
        self.assertEqual(cleared.status_code, 200, cleared.content)
        self.assertEqual(cleared.json()['description'], '')
        self.assertEqual(cleared.json()['pdf_url'], '')

    def test_read_draft_returns_stored_pdf_url(self):
        problem = self.create()
        self.token.scopes = [MCPAction.READ_DRAFT]
        self.token.save(update_fields=['scopes'])
        url = reverse('authoring_get_draft', args=[self.code])
        for pdf_url in ('', '/pdf/example.pdf', 'https://example.org/statement.pdf'):
            with self.subTest(pdf_url=pdf_url):
                Problem.objects.filter(pk=problem.pk).update(pdf_url=pdf_url)
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.json()['pdf_url'], pdf_url)
        Problem.objects.filter(pk=problem.pk).update(is_organization_private=True)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 404, response.content)
        self.assertNotIn('pdf_url', response.json())

    def test_invalid_statement_metadata_is_rejected_atomically(self):
        problem = self.create()
        for invalid in ({'name': ' '}, {'name': 'x' * 101}, {'description': 'bad\0text'}, {'description': None},
                        {'show_statement': False}, {'pdf_url': 'javascript:alert(1)'}, {'pdf_url': '//example.org/pdf'},
                        {'pdf_url': '/pdf/' + 'a' * 200}, {'is_organization_private': False}):
            with self.subTest(invalid=invalid):
                response = self.patch_metadata({'name': 'Changed', 'points': 20, **invalid})
                self.assertEqual(response.status_code, 400, response.content)
        problem.refresh_from_db()
        self.assertEqual(problem.name, self.draft['name'])
        self.assertEqual(problem.description, self.draft['description'])
        self.assertEqual(problem.points, 10)
        self.assertEqual(problem.pdf_url, '')

    def test_metadata_tools_require_their_own_scopes_and_reject_organization_private_problems(self):
        problem = self.create()
        changes = {'points': 50, 'name': 'Changed', 'description': 'New statement', 'pdf_url': '/pdf/new.pdf'}
        self.token.scopes = [MCPAction.CREATE_DRAFT, MCPAction.READ_DRAFT]
        self.token.save(update_fields=['scopes'])
        self.assertEqual(self.client.get(reverse('authoring_list_taxonomy')).status_code, 403)
        self.assertEqual(self.patch_metadata(changes).status_code, 403)
        self.token.scopes = [MCPAction.UPDATE_DRAFT]
        self.token.save(update_fields=['scopes'])
        Problem.objects.filter(pk=problem.pk).update(is_public=True, is_organization_private=True)
        self.assertEqual(self.patch_metadata(changes).status_code, 404)
        problem.refresh_from_db()
        self.assertEqual(problem.points, 10)
        self.assertEqual(problem.name, self.draft['name'])
        self.assertEqual(problem.pdf_url, '')

    def test_read_and_update_public_problem_with_organization_link(self):
        problem = self.create()
        Problem.objects.filter(pk=problem.pk).update(is_public=True)
        organization = create_organization('metadata-org')
        problem.organizations.add(organization)
        self.token.scopes = [MCPAction.READ_DRAFT, MCPAction.UPDATE_DRAFT]
        self.token.save(update_fields=['scopes'])
        url = reverse('authoring_get_draft', args=[self.code])
        self.assertEqual(self.client.get(url).status_code, 200)
        updates = {'name': 'Public problem', 'description': 'New body', 'points': 20, 'pdf_url': '/pdf/public.pdf'}
        response = self.patch_metadata(updates)
        self.assertEqual(response.status_code, 200, response.content)
        readback = self.client.get(url).json()
        self.assertEqual({field: readback[field] for field in updates}, updates)
        problem.refresh_from_db()
        self.assertTrue(problem.is_public)
        self.assertFalse(problem.is_organization_private)
        self.assertEqual(list(problem.organizations.all()), [organization])

    def test_mirror_metadata_reads_and_updates_only_the_mirror(self):
        root = create_problem(self.code + '_root', description='Root statement', pdf_url='/pdf/root.pdf',
                              is_organization_private=True)
        mirror = create_problem(self.code, mirror_of=root, description='Mirror statement', pdf_url='/pdf/mirror.pdf',
                                is_public=True)
        self.token.scopes = [MCPAction.READ_DRAFT, MCPAction.UPDATE_DRAFT]
        self.token.save(update_fields=['scopes'])
        url = reverse('authoring_get_draft', args=[mirror.code])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.content)
        result = response.json()
        self.assertEqual(result['description'], mirror.description)
        self.assertEqual(result['pdf_url'], mirror.pdf_url)
        self.assertNotIn('test_data', result)
        self.assertNotIn('sources', result)

        group = create_problem_group('mirror-metadata')
        problem_type = create_problem_type('mirror-graph')
        updates = {'name': 'Updated mirror', 'description': 'Updated statement', 'pdf_url': '/pdf/new-mirror.pdf',
                   'group_id': group.pk, 'type_ids': [problem_type.pk], 'points': 25}
        with patch.object(Problem, '_rescore', autospec=True) as rescore:
            response = self.patch_metadata(updates)
            self.assertEqual(response.status_code, 200, response.content)
        rescore.assert_called_once()
        self.assertEqual(rescore.call_args.args[0].pk, mirror.pk)
        readback = self.client.get(url).json()
        self.assertEqual({field: readback[field] for field in updates}, updates)
        mirror.refresh_from_db()
        self.assertEqual(mirror.mirror_of_id, root.pk)
        self.assertTrue(mirror.is_public)
        root.refresh_from_db()
        self.assertEqual(root.description, 'Root statement')
        self.assertEqual(root.pdf_url, '/pdf/root.pdf')
        self.assertEqual(root.points, 1)

        Problem.objects.filter(pk=mirror.pk).update(is_organization_private=True)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.patch_metadata({'description': 'Forbidden'}).status_code, 404)

    def test_mirror_operations_do_not_access_tests_or_invocations(self):
        root = create_problem(self.code + '_root')
        mirror = create_problem(self.code, mirror_of=root, is_public=True)
        invocation = ProblemInvocation.objects.create(problem=mirror, created_by=self.actor,
                                                      username=self.actor.username)
        routes = [
            ('authoring_apply_tests', 'post', [mirror.code]),
            ('authoring_edit_test_checker', 'post', [mirror.code]),
            ('authoring_unlock_tests', 'post', [mirror.code]),
            ('authoring_add_sources', 'post', [mirror.code]),
            ('authoring_run_invocation', 'post', [mirror.code]),
            ('authoring_invocation_report', 'get', [mirror.code, invocation.pk]),
        ]
        for name, method, args in routes:
            with self.subTest(route=name):
                self.assertEqual(getattr(self.client, method)(reverse(name, args=args)).status_code, 404)

    def test_audit_records_actions_and_rolls_up_successful_reads(self):
        self.create()
        self.assertEqual(self.post_json('authoring_create_draft', self.draft).status_code, 409)
        write_logs = MCPRequestLog.objects.filter(token=self.token, action=MCPAction.CREATE_DRAFT)
        self.assertCountEqual(write_logs.values_list('status_code', 'problem_code', 'request_count'),
                              [(201, self.code, 1), (409, self.code, 1)])
        now = timezone.now().replace(minute=5, second=0, microsecond=0)
        url = reverse('authoring_get_draft', args=[self.code])
        with patch('judge.utils.mcp.timezone.now', return_value=now):
            for _ in range(2):
                self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(MCPRequestLog.objects.get(token=self.token, action=MCPAction.READ_DRAFT).request_count, 2)
        self.token.refresh_from_db()
        self.assertIsNotNone(self.token.last_used_at)

    def test_token_scope_changes_and_revocation_take_effect_on_next_request(self):
        self.create()
        self.token.scopes = [MCPAction.READ_DRAFT]
        self.token.save(update_fields=['scopes'])
        url = reverse('authoring_get_draft', args=[self.code])
        self.assertEqual(self.client.get(url).status_code, 200)
        refused = self.client.post(reverse('authoring_unlock_tests', args=[self.code]))
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(refused.json()['error']['code'], 'scope_required')
        self.token.revoked_at = timezone.now()
        self.token.save(update_fields=['revoked_at'])
        self.assertEqual(self.client.get(url).status_code, 401)
        self.assertTrue(MCPRequestLog.objects.filter(token=self.token, status_code=401).exists())

    def test_all_problem_operations_reject_organization_private_problems(self):
        problem = self.create()
        problem.organizations.add(create_organization('authoring-org'))
        Problem.objects.filter(pk=problem.pk).update(is_public=True, is_organization_private=True)
        routes = [
            ('authoring_get_draft', 'get', [self.code]),
            ('authoring_update_draft', 'patch', [self.code]),
            ('authoring_apply_tests', 'post', [self.code]),
            ('authoring_edit_test_checker', 'post', [self.code]),
            ('authoring_unlock_tests', 'post', [self.code]),
            ('authoring_add_sources', 'post', [self.code]),
            ('authoring_run_invocation', 'post', [self.code]),
            ('authoring_invocation_report', 'get', [self.code, uuid.uuid4()]),
        ]
        for name, method, args in routes:
            with self.subTest(route=name):
                self.assertEqual(getattr(self.client, method)(reverse(name, args=args)).status_code, 404)

    def test_apply_rolls_back_failed_compilation_and_rejects_unsafe_zip_paths(self):
        problem = self.create()
        self.assertEqual(self.upload_tests(extra_path='../escape').status_code, 400)
        self.assertEqual(self.upload_tests(first_weight=0).status_code, 400)
        problem.refresh_from_db()
        self.assertFalse(problem.is_locked)
        self.assertFalse(ProblemData.objects.filter(problem=problem).exists())
        self.assertFalse(problem.cases.exists())
        self.assertFalse(self.folder.exists())

    def test_apply_and_update_checker_without_replacing_tests(self):
        problem = self.create()
        # Compiling the problem writes init.yml; checker execution belongs to the judge.
        response = self.upload_tests(checker_settings=json.dumps({'checker': 'bridged', 'checker_type': 'testlib',
                                                                'treat_checker_points_as_percentage': False}),
                                     custom_checker=SimpleUploadedFile('check.cpp', b'int main() { return 0; }'))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIs(response.json()['treat_checker_points_as_percentage'], False)
        before = response.json()
        data = ProblemData.objects.get(problem=problem)
        archive = Path(data.zipfile.path).read_bytes()
        cases = list(problem.cases.values_list('pk', flat=True))
        endpoint = 'authoring_edit_test_checker'
        args = [self.code]
        change = {'treat_checker_points_as_percentage': True}
        read_only_token = issue_token(MCPToken(name='Read only', owner=self.actor, scopes=[MCPAction.READ_DRAFT]))
        denied = self.client.post(reverse(endpoint, args=args), change, content_type='application/json',
                                  HTTP_X_CLUEOJ_AUTHORING_TOKEN=read_only_token)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(self.post_json(endpoint, change, args).status_code, 409)
        with patch('judge.utils.test_data_lock.abort_test_submissions'):
            self.client.post(reverse('authoring_unlock_tests', args=args))
            invalid = self.post_json(endpoint, {'checker_type': 'cms', **change}, args)
            self.assertEqual(invalid.status_code, 400, invalid.content)
            data.refresh_from_db()
            self.assertIs(json.loads(data.checker_args)['treat_checker_points_as_percentage'], False)
            changed = self.post_json(endpoint, change, args)
        self.assertEqual(changed.status_code, 200, changed.content)
        self.assertIs(changed.json()['treat_checker_points_as_percentage'], True)
        self.assertEqual(changed.json()['checker_type'], 'testlib')
        self.assertTrue(changed.json()['locked'])
        self.assertEqual(changed.json()['groups'], before['groups'])
        self.assertNotEqual(changed.json()['manifest_sha256'], before['manifest_sha256'])
        self.assertEqual(Path(data.zipfile.path).read_bytes(), archive)
        self.assertEqual(list(problem.cases.values_list('pk', flat=True)), cases)
        config = yaml.safe_load((self.folder / 'init.yml').read_text())
        self.assertEqual(config['checker']['args'], {'files': 'check.cpp', 'lang': 'CPP17', 'type': 'testlib',
                                                     'treat_checker_points_as_percentage': True})

    def test_apply_run_and_read_report_through_api(self):
        problem = self.create()
        Problem.objects.filter(pk=problem.pk).update(is_public=True)
        applied = self.upload_tests()
        self.assertEqual(applied.status_code, 200, applied.content)
        self.assertTrue(applied.json()['locked'])
        self.assertTrue(applied.json()['manifest_sha256'])
        self.assertEqual([group['mode'] for group in applied.json()['groups']], ['sum', 'min'])
        self.assertEqual(self.upload_tests().status_code, 409)
        self.assertTrue(problem.data_files.has_yml())

        source = {'filename': 'accepted.py', 'source': 'print(input())', 'language': self.language.key,
                  'overall': 'AC', 'subtasks': {'1': 'AC', '2': 'AC'}}
        bad_batch = {'sources': [source, {**source, 'filename': 'bad.py', 'subtasks': {'3': 'AC'}}]}
        self.assertEqual(self.post_json('authoring_add_sources', bad_batch, [self.code]).status_code, 400)
        self.assertFalse(problem.invocation_sources.exists())
        configured = self.post_json('authoring_add_sources', {'sources': [source]}, [self.code])
        self.assertEqual(configured.status_code, 201, configured.content)
        source_id = configured.json()['sources'][0]['id']
        request = {'source_ids': [source_id], 'request_key': str(uuid.uuid4())}
        with patch('judge.utils.invocations.enqueue_invocation') as enqueue:
            with self.captureOnCommitCallbacks(execute=True):
                first = self.post_json('authoring_run_invocation', request, [self.code])
                retry = self.post_json('authoring_run_invocation', request, [self.code])
        self.assertEqual(first.status_code, 202, first.content)
        self.assertEqual(first.json(), retry.json())
        enqueue.assert_called_once()
        invocation = ProblemInvocation.objects.get(pk=first.json()['invocation_id'])
        logs = MCPRequestLog.objects.filter(token=self.token, action=MCPAction.RUN_INVOCATION, status_code=202)
        self.assertEqual(list(logs.values_list('invocation_id', flat=True)), [invocation.pk, invocation.pk])
        report_url = reverse('authoring_invocation_report', args=[self.code, invocation.pk])
        self.assertFalse(self.client.get(report_url).json()['finished'])
        Submission.objects.filter(pk=invocation.items.get().submission_id).update(status='CE', error='Compile error')
        report = self.client.get(report_url, {'limit': 1}).json()
        self.assertTrue(report['finished'])
        self.assertEqual(report['count'], 1)
        self.assertEqual(report['row_count'], 2)
        self.assertEqual(len(report['rows']), 1)
        self.assertEqual(report['overall'][0]['actual'], 'CE')
        self.assertTrue(report['columns'][0]['mismatch'])

        with patch('judge.utils.test_data_lock.abort_test_submissions'):
            unlocked = self.client.post(reverse('authoring_unlock_tests', args=[self.code]))
        self.assertEqual(unlocked.json(), {'locked': False, 'aborted_submissions': 0})
        replacement = self.upload_tests(first_weight=2)
        self.assertEqual(replacement.status_code, 200, replacement.content)
        self.assertNotEqual(applied.json()['manifest_sha256'], replacement.json()['manifest_sha256'])
