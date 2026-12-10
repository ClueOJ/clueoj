import csv
import io
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections, connection
from django.test import Client, TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse

from judge.models import Profile
from judge.models.tests.util import create_organization, create_user
from judge.views import import_users


def csv_upload(*rows, columns=import_users.CSV_COLUMNS, encoding='utf-8-sig'):
    output = io.StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow(columns)
    writer.writerows(rows)
    return SimpleUploadedFile('accounts.csv', output.getvalue().encode(encoding), content_type='text/csv')


class ImportUsersTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = create_user('import_admin', is_staff=True, is_superuser=True)
        cls.staff = create_user('import_staff', is_staff=True)
        cls.first_org = create_organization('lop-10a', slots=4)
        cls.second_org = create_organization('doi-tuyen', slots=4)

    def setUp(self):
        self.url = reverse('import_users')
        self.client.force_login(self.admin)

    def post(self, *rows, **kwargs):
        return self.client.post(self.url, {'csv_file': csv_upload(*rows, **kwargs)})

    def test_only_superusers_can_use_the_page_sample_and_upload(self):
        for actor, expected_status in ((None, 302), (self.staff, 403)):
            with self.subTest(actor=actor):
                self.client.logout()
                if actor is not None:
                    self.client.force_login(actor)
                self.assertEqual(self.client.get(self.url).status_code, expected_status)
                self.assertEqual(self.client.get(self.url, {'sample': '1'}).status_code, expected_status)
                self.assertEqual(self.post(('blocked_user', '', '', '', '')).status_code, expected_status)
        self.assertFalse(User.objects.filter(username='blocked_user').exists())

    def test_page_and_sample(self):
        self.assertEqual(self.url, '/tools/import-users/')
        self.assertRedirects(self.client.get('/import-users/'), self.url)
        self.assertRedirects(self.client.get('/import-users/?sample=1'), self.url + '?sample=1')
        page = self.client.get(self.url, HTTP_ACCEPT_LANGUAGE='en')
        self.assertContains(page, '<h2>Tools')
        self.assertContains(page, 'class="button" href="/tools/import-users/" aria-current="page"')
        self.assertContains(page, '<strong>Import users</strong>')
        self.assertContains(page, 'Tải CSV mẫu')
        response = self.client.get(self.url, {'sample': '1'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Disposition'], 'attachment; filename="import-users-sample.csv"')
        rows = list(csv.reader(io.StringIO(response.content.decode('utf-8-sig'))))
        self.assertEqual(rows[0], list(import_users.CSV_COLUMNS))
        self.assertEqual([tuple(row) for row in rows[1:]], list(import_users.SAMPLE_ROWS))

    def test_import_returns_supplied_and_generated_passwords_and_adds_org_memberships(self):
        supplied_row = ('student_2', 'Trần, "Bảo"', '001', '', 'lop-10a | doi-tuyen | lop-10a')
        generated_row = ('student_1', 'Nguyễn Minh An', '', 'Minh An', '')
        response = self.post(supplied_row, generated_row)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Disposition'], 'attachment; filename="import-users-result.csv"')
        self.assertIn('no-store', response['Cache-Control'])
        rows = list(csv.reader(io.StringIO(response.content.decode('utf-8-sig'))))
        self.assertEqual(rows[0], list(import_users.CSV_COLUMNS))
        self.assertEqual(rows[1], list(supplied_row))
        self.assertEqual(rows[2][:2] + rows[2][3:], list(generated_row[:2] + generated_row[3:]))
        generated_password = rows[2][2]
        self.assertTrue(generated_password)

        supplied = User.objects.get(username='student_2')
        self.assertEqual(supplied.first_name, supplied_row[1])
        self.assertTrue(supplied.check_password('001'))
        self.assertNotEqual(supplied.password, '001')
        self.assertTrue(supplied.is_active)
        self.assertFalse(supplied.is_staff)
        self.assertFalse(supplied.is_superuser)
        self.assertEqual(supplied.profile.display_name, supplied.username)
        self.assertEqual(list(supplied.profile.organizations.values_list('slug', flat=True)), ['lop-10a', 'doi-tuyen'])
        self.assertEqual(self.first_org.members.count(), 1)
        self.assertEqual(self.second_org.members.count(), 1)
        generated = User.objects.get(username='student_1')
        self.assertTrue(generated.check_password(generated_password))
        self.assertEqual(generated.profile.display_name, 'Minh An')
        self.assertFalse(generated.profile.organizations.exists())

    def test_existing_inactive_username_on_last_row_rejects_batch_before_hashing(self):
        existing = create_user('already_exists', is_active=False)
        with patch('judge.views.import_users._prepare_accounts') as prepare:
            response = self.post(('new_account', '', '', '', 'lop-10a'), ('already_exists', '', '', '', ''))
        prepare.assert_not_called()
        self.assertContains(response, 'Dòng 3: username already_exists đã tồn tại.', status_code=400)
        self.assertFalse(User.objects.filter(username='new_account').exists())
        self.assertEqual(User.objects.get(pk=existing.pk).password, existing.password)
        self.assertFalse(self.first_org.members.exists())

    def test_duplicate_in_csv_and_bad_record_shape_are_reported(self):
        response = self.post(('duplicate', '', 'hidden-value', '', ''), ('too_few',), ('DUPLICATE', '', '', '', ''))
        self.assertContains(response, 'Dòng 3: cần đúng năm ô.', status_code=400)
        self.assertContains(response, 'Dòng 4: username DUPLICATE trùng với dòng 2.', status_code=400)
        self.assertNotContains(response, 'hidden-value', status_code=400)
        self.assertFalse(User.objects.filter(username='duplicate').exists())

    def test_unknown_org_and_capacity_reject_the_whole_file(self):
        self.first_org.slots = 1
        self.first_org.save(update_fields=['slots'])
        response = self.post(('new_account_1', '', '', '', 'lop-10a|missing'),
                             ('new_account_2', '', '', '', 'lop-10a'))
        self.assertContains(response, 'Dòng 2: không tìm thấy tổ chức có slug missing.', status_code=400)
        self.assertContains(response, 'Dòng 2, 3: tổ chức lop-10a không đủ chỗ cho 2 tài khoản.', status_code=400)
        self.assertFalse(User.objects.filter(username__startswith='new_account_').exists())
        self.assertFalse(self.first_org.members.exists())

    def test_plain_utf8_and_reordered_columns(self):
        columns = ('org', 'password', 'overridenames', 'fullname', 'username')
        row = ('', ' abc ', '', 'Nguyễn An', 'new_account')
        response = self.post(row, columns=columns, encoding='utf-8')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(csv.reader(io.StringIO(response.content.decode('utf-8-sig')))),
                         [list(columns), list(row)])
        self.assertTrue(User.objects.get(username='new_account').check_password(' abc '))

    def test_post_requires_csrf_token(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        self.assertEqual(client.get(self.url).status_code, 200)
        row = ('test_csrf', '', '', '', '')
        response = client.post(self.url, {'csv_file': csv_upload(row)})
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        self.assertFalse(User.objects.filter(username='test_csrf').exists())
        response = client.post(self.url, {'csv_file': csv_upload(row)},
                               HTTP_X_CSRFTOKEN=client.cookies['csrftoken'].value)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(User.objects.filter(username='test_csrf').exists())


@skipUnlessDBFeature('has_select_for_update')
class ImportUsersRaceTests(TransactionTestCase):
    def test_competing_requests_roll_back_the_losing_batch(self):
        admin = create_user('import_admin', is_superuser=True)
        barrier = Barrier(2)
        validate_database = import_users._validate_database

        def validate(rows, *, lock_organizations=False):
            organizations = validate_database(rows, lock_organizations=lock_organizations)
            if lock_organizations:
                barrier.wait(timeout=15)
            return organizations

        def submit(username):
            close_old_connections()
            try:
                client = Client()
                client.force_login(admin)
                return client.post(reverse('import_users'), {'csv_file': csv_upload(
                    (username, '', '', '', ''), ('shared_username', '', '', '', ''),
                )})
            finally:
                connection.close()

        with patch.object(import_users, '_validate_database', side_effect=validate):
            with ThreadPoolExecutor(max_workers=2) as pool:
                responses = list(pool.map(submit, ('alpha_account', 'beta_account')))

        self.assertEqual(sorted(response.status_code for response in responses), [200, 400])
        failure = next(response for response in responses if response.status_code == 400)
        self.assertContains(failure, 'Dòng 3: username shared_username đã tồn tại.', status_code=400)
        self.assertEqual(User.objects.filter(username__in=('alpha_account', 'beta_account')).count(), 1)
        self.assertEqual(Profile.objects.exclude(user=admin).count(), 2)
