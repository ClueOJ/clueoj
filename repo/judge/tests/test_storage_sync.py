from concurrent.futures import ThreadPoolExecutor
from unittest.mock import PropertyMock, patch

from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from judge.models import Problem
from judge.models.storage import StorageProblemUsage, StorageSyncDeadLetter, StorageSyncLease, StorageSystemStatus
from judge.models.tests.util import create_problem
from judge.tasks import storage


def event(problem, **values):
    return {'external_id': str(problem.pk), 'code': problem.code, **values}


@override_settings(STORAGE_PLATFORM_ENABLED=True, STORAGE_CATALOG_SYNC_ENABLED=True)
class StorageSyncPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.first = create_problem('syncfirst')
        cls.second = create_problem('syncsecond')
        cls.status = StorageSystemStatus.objects.create(id=1, sync_cursor='start')

    def setUp(self):
        for name in ('_rebuild_organization_usage', '_prune_usage_samples', '_update_system_status'):
            mock = patch.object(storage, name)
            mock.start()
            self.addCleanup(mock.stop)
        fetch = patch.object(storage.storage_client, 'get_sync_changes')
        self.fetch = fetch.start()
        self.addCleanup(fetch.stop)

    def assertCursor(self, cursor):
        self.status.refresh_from_db()
        self.assertEqual(self.status.sync_cursor, cursor)

    def test_unchanged_full_page_only_reads_three_times(self):
        Problem.objects.bulk_create([
            Problem(code='batch%d' % i, name='Test', group_id=self.first.group_id, time_limit=1,
                    memory_limit=65536, points=1) for i in range(500)
        ])
        changes = [
            event(problem, owner_organization='42', logical_bytes='9007199254740993', r2_status='ready',
                  snapshot_generation='7', schema_version='1', observed_at='2024-01-01T00:00:00Z')
            for problem in Problem.objects.filter(code__startswith='batch')
        ]
        self.assertEqual(len(changes), 500)
        created = storage._apply_sync_page(changes)
        self.assertEqual(created['created'], 500)
        timestamps = dict(StorageProblemUsage.objects.values_list('pk', 'updated_at'))
        for change in changes:
            change['updated_at'] = timezone.now().isoformat()
        with self.assertNumQueries(3) as queries:
            replay = storage._apply_sync_page(changes)
        self.assertTrue(all(query['sql'].startswith('SELECT') for query in queries))
        self.assertEqual(replay['unchanged'], 500)
        self.assertEqual(dict(StorageProblemUsage.objects.values_list('pk', 'updated_at')), timestamps)

    def test_sparse_updates_only_write_changed_fields_and_rows(self):
        other = create_problem('syncother')
        changes = [event(problem, local_status='missing') for problem in (self.first, self.second, other)]
        storage._apply_sync_page(changes)
        before = timezone.now() - timezone.timedelta(days=1)
        StorageProblemUsage.objects.update(updated_at=before)
        changes[0]['logical_bytes'] = '9007199254740993'
        changes[1]['logical_bytes'] = 1024
        with CaptureQueriesContext(connection) as queries:
            result = storage._apply_sync_page(changes)
        writes = [q['sql'] for q in queries if q['sql'].startswith('UPDATE')]
        self.assertEqual(len(writes), 1)
        self.assertIn('logical_bytes', writes[0])
        self.assertIn('updated_at', writes[0])
        self.assertNotIn('local_ready_at', writes[0])
        self.assertEqual(result['updated'], 2)
        self.assertEqual(result['unchanged'], 1)
        rows = StorageProblemUsage.objects.in_bulk()
        self.assertEqual(rows[self.first.pk].logical_bytes, 9007199254740993)
        self.assertEqual(rows[self.second.pk].logical_bytes, 1024)
        self.assertGreater(rows[self.first.pk].updated_at, before)
        self.assertEqual(rows[other.pk].updated_at, before)

    def test_stale_recovery_uses_one_shared_update(self):
        changes = [event(self.first), event(self.second)]
        storage._apply_sync_page(changes)
        storage.storage_mark_stale()
        with self.assertNumQueries(4) as queries:
            storage._apply_sync_page(changes)
        writes = [q['sql'] for q in queries if q['sql'].startswith('UPDATE')]
        self.assertEqual(len(writes), 1)
        self.assertNotIn('CASE', writes[0])
        self.assertFalse(StorageProblemUsage.objects.filter(stale=True).exists())

    def test_duplicate_changes_that_cancel_do_not_touch_usage(self):
        initial = event(self.first, logical_bytes=123, snapshot_generation=7)
        storage._apply_sync_page([initial])
        before = StorageProblemUsage.objects.get().updated_at
        with self.assertNumQueries(3):
            result = storage._apply_sync_page([event(self.first, logical_bytes=456, snapshot_generation=7), initial])
        self.assertEqual(result['unchanged'], 1)
        self.assertEqual(StorageProblemUsage.objects.get().updated_at, before)

    def test_invalid_intermediate_event_cannot_be_hidden_by_later_update(self):
        for invalid in (event(self.first, schema_version='wrong'), event(self.first, logical_bytes=None)):
            self.fetch.return_value = ([invalid, event(self.first)], 'end', False)
            with self.assertRaises(storage.StorageSyncMalformedChange):
                storage.storage_sync_catalog.run()
            self.assertCursor('start')
            self.assertFalse(StorageProblemUsage.objects.exists())

    def test_duplicate_ids_in_and_across_pages_keep_intermediate_state(self):
        self.fetch.side_effect = [
            ([event(self.first, quota_bytes='700', owner_organization='42', mirror_of='12', mirror_root='9'),
              {'problem_pk': self.first.pk, 'type': 'tombstone'},
              event(self.first, quota_bytes=0, local_status='missing', snapshot_generation=7)], 'middle', True),
            ([event(self.first, owner_organization=None, mirror_of=None, snapshot_generation=7,
                    last_accessed_at='2024-01-02T00:00:00Z', observed_at='2024-01-01T00:00:00Z'),
              event(self.second, downloadable=True), {'problem_pk': self.second.pk, 'event_type': 'deleted'}],
             'end', False),
        ]
        storage.storage_sync_catalog.run()
        self.assertCursor('end')
        calls = [call.kwargs for call in self.fetch.call_args_list]
        self.assertEqual([call['cursor'] for call in calls], ['start', 'middle'])
        self.assertEqual(calls[0]['until'], calls[1]['until'])
        first = StorageProblemUsage.objects.get(pk=self.first.pk)
        self.assertEqual(first.catalog_state, 'present')
        self.assertIsNone(first.deleted_at)
        self.assertEqual(first.quota_bytes, 700)
        self.assertIsNone(first.owner_organization_id)
        self.assertIsNone(first.mirror_of_external_id)
        self.assertEqual(first.mirror_root_external_id, '9')
        self.assertEqual(first.local_ready_at.isoformat(), '2024-01-02T00:00:00+00:00')
        second = StorageProblemUsage.objects.get(pk=self.second.pk)
        self.assertEqual(second.catalog_state, 'deleted')
        self.assertIsNotNone(second.deleted_at)
        self.assertFalse(second.downloadable)

    def test_dead_letters_close_for_live_and_missing_local_ids_only(self):
        ids = [str(self.first.pk), str(self.first.pk), '999999', '005', 'orphan:1', '2147483648']
        StorageSyncDeadLetter.objects.bulk_create([
            StorageSyncDeadLetter(change_key=str(i), external_id=value, reason='test') for i, value in enumerate(ids)
        ])
        changes = [event(self.first)] + [{'external_id': value, 'event_kind': 'delete'} for value in ids[2:]]
        self.fetch.return_value = (changes, 'end', False)
        storage.storage_sync_catalog.run()
        self.assertCursor('end')
        self.assertEqual(StorageProblemUsage.objects.count(), 1)
        open_ids = StorageSyncDeadLetter.objects.filter(resolved_at__isnull=True).values_list('external_id', flat=True)
        self.assertCountEqual(open_ids, ids[3:])

    def test_cursor_failure_rolls_back_new_existing_and_missing_problems(self):
        first = StorageProblemUsage.objects.create(problem=self.first, logical_bytes=12, stale=True)
        letter = StorageSyncDeadLetter.objects.create(change_key='old', external_id='999999', reason='missing')
        self.fetch.return_value = ([event(self.first), event(self.second), {'external_id': '999999'}], 'end', False)
        with patch.object(StorageSystemStatus, 'save', side_effect=RuntimeError('cursor write failed')):
            with self.assertRaisesRegex(RuntimeError, 'cursor write failed'):
                storage.storage_sync_catalog.run()
        first.refresh_from_db()
        letter.refresh_from_db()
        self.assertTrue(first.stale)
        self.assertEqual(first.logical_bytes, 12)
        self.assertFalse(StorageProblemUsage.objects.filter(pk=self.second.pk).exists())
        self.assertIsNone(letter.resolved_at)
        self.assertCursor('start')

    def test_failed_bulk_update_rolls_back_insert_in_same_page(self):
        other = create_problem('syncother')
        storage._apply_sync_page([event(self.first), event(self.second)])
        changes = [event(self.first, logical_bytes=1), event(self.second, logical_bytes=2), event(other)]
        self.fetch.return_value = (changes, 'end', False)
        with patch.object(StorageProblemUsage.objects, 'bulk_update', side_effect=RuntimeError('write failed')):
            with self.assertRaisesRegex(RuntimeError, 'write failed'):
                storage.storage_sync_catalog.run()
        self.assertCursor('start')
        self.assertFalse(StorageProblemUsage.objects.filter(pk=other.pk).exists())
        self.assertEqual(StorageProblemUsage.objects.filter(logical_bytes=0).count(), 2)

    def test_lease_expiry_during_page_rolls_back_changes(self):
        letter = StorageSyncDeadLetter.objects.create(change_key='old', external_id='999999', reason='missing')
        self.fetch.return_value = ([{'external_id': '999999'}, event(self.first)], 'end', False)
        with patch.object(StorageSyncLease, 'is_expired', new_callable=PropertyMock, side_effect=[False, True]):
            with self.assertRaises(storage.StorageSyncLeaseLost):
                storage.storage_sync_catalog.run()
        letter.refresh_from_db()
        self.assertIsNone(letter.resolved_at)
        self.assertFalse(StorageProblemUsage.objects.exists())
        self.assertCursor('start')

    def test_malformed_second_page_leaves_first_page_committed(self):
        letter = StorageSyncDeadLetter.objects.create(change_key='old', external_id='999999', reason='missing')
        self.fetch.side_effect = [
            ([event(self.first)], 'safe', True),
            ([{'external_id': '999999'}, event(self.second, schema_version=999)], 'end', False),
        ]
        with self.assertRaises(storage.StorageSyncMalformedChange):
            storage.storage_sync_catalog.run()
        self.assertCursor('safe')
        letter.refresh_from_db()
        self.assertIsNone(letter.resolved_at)
        self.assertEqual(StorageProblemUsage.objects.get().pk, self.first.pk)

    def test_bad_cursor_does_not_resolve_missing_ids(self):
        letter = StorageSyncDeadLetter.objects.create(change_key='old', external_id='999999', reason='missing')
        for bad_cursor in (None, 'start'):
            self.fetch.return_value = ([{'external_id': '999999'}], bad_cursor, True)
            with self.assertRaises(storage.StorageSyncMalformedChange):
                storage.storage_sync_catalog.run()
        letter.refresh_from_db()
        self.assertIsNone(letter.resolved_at)
        self.assertCursor('start')

    def test_empty_page_can_advance_cursor(self):
        self.fetch.return_value = ([], 'end', False)
        storage.storage_sync_catalog.run()
        self.assertCursor('end')
        self.assertFalse(StorageProblemUsage.objects.exists())

    def test_empty_page_cannot_claim_more_without_progress(self):
        self.fetch.return_value = ([], 'start', True)
        with self.assertRaises(storage.StorageSyncMalformedChange):
            storage.storage_sync_catalog.run()
        self.assertCursor('start')

    def test_fetch_failure_marks_stale_without_advancing(self):
        usage = StorageProblemUsage.objects.create(problem=self.first, stale=False)
        self.fetch.return_value = (None, None, False)
        with self.assertRaises(storage.StorageSyncUnavailable):
            storage.storage_sync_catalog.run()
        self.assertCursor('start')
        usage.refresh_from_db()
        self.assertTrue(usage.stale)
        self.assertFalse(StorageSyncLease.objects.exists())


@skipUnlessDBFeature('has_select_for_update')
@override_settings(STORAGE_PLATFORM_ENABLED=True, STORAGE_CATALOG_SYNC_ENABLED=True)
class StorageSyncConcurrencyTests(TransactionTestCase):
    def test_celery_retries_from_commit_if_projection_disappears(self):
        first = create_problem('syncstable')
        other = create_problem('syncrace')
        StorageProblemUsage.objects.create(problem=other, code=other.code, stale=False)
        StorageSystemStatus.objects.create(id=1, sync_cursor='start')
        cursors = []

        def delete_projection():
            try:
                StorageProblemUsage.objects.filter(pk=other.pk).delete()
            finally:
                connection.close()

        def after_discovery(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if len(cursors) == 2 and 'LEFT OUTER JOIN' in sql and StorageProblemUsage._meta.db_table in sql:
                self.assertNotIn('FOR UPDATE', sql)
                pool.submit(delete_projection).result(timeout=5)
            return result

        def fetch(cursor, **kwargs):
            cursors.append(cursor)
            if len(cursors) == 3:
                self.assertEqual(StorageSystemStatus.objects.get(pk=1).sync_cursor, 'middle')
                self.assertEqual(StorageProblemUsage.objects.get(pk=first.pk).logical_bytes, 10)
            if cursor == 'start':
                return [event(first, logical_bytes=10)], 'middle', True
            return [event(first, logical_bytes=20), event(other)], 'end', False

        with ThreadPoolExecutor(max_workers=1) as pool, connection.execute_wrapper(after_discovery), \
                patch.object(storage.storage_client, 'get_sync_changes', side_effect=fetch), \
                patch.object(storage, '_rebuild_organization_usage'), patch.object(storage, '_update_system_status'):
            storage.storage_sync_catalog.apply(throw=False).get(propagate=True)
        self.assertEqual(cursors, ['start', 'middle', 'middle'])
        self.assertEqual(StorageSystemStatus.objects.get(pk=1).sync_cursor, 'end')
        self.assertEqual(StorageProblemUsage.objects.get(pk=first.pk).logical_bytes, 20)
        self.assertFalse(StorageProblemUsage.objects.get(pk=other.pk).stale)
        self.assertFalse(StorageSyncLease.objects.exists())
