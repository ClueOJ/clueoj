import json
import tempfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib import admin
from django.core.cache import cache
from django.test import TestCase, override_settings

from judge.models import ExamCategory, ExamTag, ExamTagProblemPoint, Problem
from judge.models.tests.util import create_problem
from judge.signals import queue_exams_snapshot_rebuild
from judge.tasks.exams import _sync_exam_tag_relations_for_exam, rebuild_exams_snapshots
from judge.utils import exams
from judge.views.problem import ProblemImportPolygon


class ExamSnapshotTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.settings_context = override_settings(CLUE_EXAMS_SNAPSHOT_ROOT=tmp.name)
        self.settings_context.enable()
        self.addCleanup(self.settings_context.disable)
        dispatch = patch.object(rebuild_exams_snapshots, 'apply_async')
        self.dispatch = dispatch.start()
        self.dispatch.return_value.id = 'snapshot'
        self.addCleanup(dispatch.stop)
        progress = patch('judge.signals.queue_exam_progress_rebuild')
        progress.start()
        self.addCleanup(progress.stop)
        self.category = ExamCategory.objects.create(name='Category')
        self.exam = ExamTag.objects.create(slug='one', name='One', exam_date=date(2026, 1, 1), category=self.category)
        self.archive = ExamTag.objects.create(slug='archive', name='Archive')
        self.problem = create_problem('snapshot_problem', is_public=True)
        self.problem.exam_tags.add(self.exam, self.archive)
        exams.build_exam_snapshots()

    def run_next(self):
        self.dispatch.assert_called_once()
        kwargs = self.dispatch.call_args.kwargs['kwargs']
        self.dispatch.reset_mock()
        return rebuild_exams_snapshots.run(**kwargs)

    def documents(self, root):
        result = {}
        for path in root.rglob('*.json'):
            data = json.loads(path.read_text())
            data.pop('generated_at')
            result[str(path.relative_to(root))] = data
        return result

    def assert_matches_clean_build(self):
        with tempfile.TemporaryDirectory() as clean, override_settings(CLUE_EXAMS_SNAPSHOT_ROOT=clean):
            exams.build_exam_snapshots()
            self.assertEqual(self.documents(self.root), self.documents(Path(clean)))

    def test_unrelated_full_and_partial_saves_skip_queue(self):
        with self.captureOnCommitCallbacks(execute=True):
            other = create_problem('outside', is_public=True)
            other.name = 'New name'
            other.save()
            other.delete()
            self.problem.description = 'Statement'
            self.problem.save()
            self.problem.name = 'Not saved'
            self.problem.save(update_fields=['description'])
            self.exam.milestone_source_note = 'Private'
            self.exam.save(update_fields=['milestone_source_note'])
            self.problem.exam_tags.add(self.exam)
        self.dispatch.assert_not_called()

    def test_only_changed_detail_files_are_written(self):
        index = exams.load_exam_index_snapshot()
        with patch.object(exams, '_atomic_write_json', wraps=exams._atomic_write_json) as write:
            self.assertEqual(exams.build_exam_snapshots(), index)
            write.assert_not_called()
            with self.captureOnCommitCallbacks(execute=True):
                self.problem.name = 'Renamed'
                self.problem.save()
                self.problem.save()
                self.problem.source = 'Official'
                self.problem.save(update_fields=['source'])
            self.assertEqual(self.run_next(), 1)
            self.assertCountEqual([args[0] for args, _ in write.call_args_list],
                                  [exams.exam_detail_path('one'), exams.exam_detail_path('archive')])
            self.assertEqual(exams.load_exam_index_snapshot(), index)
        self.assert_matches_clean_build()

    def test_visibility_uses_persisted_fields_even_on_deferred_problem(self):
        problem = Problem.objects.only('code', 'is_organization_private').get(pk=self.problem.pk)
        with self.captureOnCommitCallbacks(execute=True):
            problem.is_organization_private = True
            problem.save(update_fields=['is_organization_private'])
        self.run_next()
        self.assertEqual(exams.load_exam_detail_snapshot('one')['problems'], [])
        with self.captureOnCommitCallbacks(execute=True):
            problem.name = 'Hidden name'
            problem.is_organization_private = False
            problem.save(update_fields=['name'])
        self.dispatch.assert_not_called()
        with self.captureOnCommitCallbacks(execute=True):
            problem.save(update_fields=['is_organization_private'])
        self.run_next()
        self.assertEqual(exams.load_exam_detail_snapshot('one')['problems'][0]['name'], 'Hidden name')
        self.assert_matches_clean_build()

    def test_archive_rename_hide_restore_and_delete(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.archive.slug = 'new'
            self.archive.save()
            self.exam.is_public = False
            self.exam.save(update_fields=['is_public'])
        self.assertEqual(self.run_next(), 0)
        self.assertIsNone(exams.load_current_exam_snapshot('archive'))
        self.assertIsNone(exams.load_current_exam_snapshot('one'))
        self.assertEqual(exams.load_current_exam_snapshot('new')['id'], self.archive.pk)
        self.assert_matches_clean_build()
        with self.captureOnCommitCallbacks(execute=True):
            self.exam.is_public = True
            self.exam.save()
            self.archive.delete()
        self.assertEqual(self.run_next(), 1)
        self.assert_matches_clean_build()

    def test_category_rename_and_set_null(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.category.name = 'Renamed'
            self.category.save()
        self.run_next()
        self.assertEqual(exams.load_exam_detail_snapshot('one')['category'], 'Renamed')
        with self.captureOnCommitCallbacks(execute=True):
            self.category.delete()
        self.run_next()
        self.assertEqual(exams.load_exam_detail_snapshot('one')['category'], '')
        self.assert_matches_clean_build()

    def test_admin_visibility_changes_and_noop(self):
        manager = admin.site._registry[Problem]
        selected = Problem.objects.filter(pk=self.problem.pk)
        with patch.object(manager, '_rescore'), patch.object(manager, 'message_user'):
            for action, count in ((manager.make_private, 0), (manager.make_public_and_update_publish_date, 1)):
                with self.captureOnCommitCallbacks(execute=True):
                    action(None, selected)
                self.run_next()
                self.assertEqual(len(exams.load_exam_detail_snapshot('one')['problems']), count)
                self.assert_matches_clean_build()
                with self.captureOnCommitCallbacks(execute=True):
                    action(None, selected)
                self.dispatch.assert_not_called()

    def test_polygon_updates_existing_points_and_repairs_missing_links(self):
        view = ProblemImportPolygon()
        view.request = SimpleNamespace(user=SimpleNamespace(is_superuser=True))
        form = SimpleNamespace(cleaned_data={'exam_tags': [self.exam], 'exam_points': 17})
        with self.captureOnCommitCallbacks(execute=True):
            view._apply_exam_tag_metadata(self.problem, form)
        self.run_next()
        self.assertEqual(exams.load_exam_detail_snapshot('one')['total_points'], 17)
        with self.captureOnCommitCallbacks(execute=True):
            view._apply_exam_tag_metadata(self.problem, form)
        self.dispatch.assert_not_called()
        extra = create_problem('extra', is_public=True)
        Problem.exam_tags.through.objects.create(problem_id=extra.pk, examtag_id=self.exam.pk)
        with self.captureOnCommitCallbacks(execute=True):
            _sync_exam_tag_relations_for_exam(self.exam.pk)
        self.run_next()
        self.assertEqual(exams.load_exam_detail_snapshot('one')['available_count'], 2)
        self.assert_matches_clean_build()

    def test_points_moved_and_clear(self):
        other = ExamTag.objects.create(slug='other', name='Other')
        point = ExamTagProblemPoint.objects.get(problem=self.problem, exam_tag=self.exam)
        with self.captureOnCommitCallbacks(execute=True):
            point.exam_tag = other
            point.save()
        self.run_next()
        self.assertEqual(exams.load_exam_detail_snapshot('one')['available_count'], 0)
        self.assertEqual(exams.load_exam_detail_snapshot('other')['available_count'], 1)
        with self.captureOnCommitCallbacks(execute=True):
            self.problem.exam_tags.clear()
        self.run_next()
        self.assert_matches_clean_build()

    def test_commit_during_worker_and_duplicate_delivery(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.exam.name = 'First'
            self.exam.save()
        original = self.dispatch.call_args.kwargs['kwargs']
        write = exams._atomic_write_json

        def edit(path, data):
            if path == exams.exam_detail_path('one'):
                with self.captureOnCommitCallbacks(execute=True):
                    self.exam.name = 'Second'
                    self.exam.save()
                    self.exam.name = 'Third'
                    self.exam.save()
            write(path, data)

        with patch.object(exams, '_atomic_write_json', side_effect=edit):
            self.run_next()
        self.assertEqual(exams.load_exam_detail_snapshot('one')['name'], 'First')
        pending = cache.get(exams.pending_snapshot_key())
        self.assertTrue(pending)
        with self.assertNumQueries(0):
            self.assertEqual(rebuild_exams_snapshots.run(**original), 1)
        self.assertEqual(cache.get(exams.pending_snapshot_key()), pending)
        self.run_next()
        self.assertEqual(exams.load_exam_detail_snapshot('one')['name'], 'Third')
        self.assert_matches_clean_build()

    def test_publish_failure_and_retry_after_partial_write(self):
        self.dispatch.side_effect = OSError('broker unavailable')
        with self.assertRaises(OSError), self.captureOnCommitCallbacks(execute=True):
            queue_exams_snapshot_rebuild()
        self.assertIsNone(cache.get(exams.pending_snapshot_key()))
        self.dispatch.side_effect = None
        self.dispatch.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            self.exam.name = 'Updated'
            self.exam.save()
        revision = self.dispatch.call_args.kwargs['kwargs']['revision']
        from os import replace

        def fail_index(src, dst):
            if dst == exams.exams_index_path():
                raise OSError('disk error')
            replace(src, dst)

        with patch('judge.utils.exams.os.replace', side_effect=fail_index), self.assertRaises(OSError):
            exams.build_exam_snapshots(revision)
        self.assertEqual(exams.load_exam_detail_snapshot('one')['name'], 'Updated')
        self.assertEqual(exams.load_exam_index_snapshot()['items'][0]['name'], 'One')
        with patch.object(exams, '_atomic_write_json', wraps=exams._atomic_write_json) as write:
            self.run_next()
            self.assertEqual([call.args[0] for call in write.call_args_list], [exams.exams_index_path()])
        self.assert_matches_clean_build()

    def test_corrupt_or_missing_detail_is_repaired(self):
        path = Path(exams.exam_detail_path('archive'))
        path.write_text('{')
        self.assertEqual(exams.load_current_exam_snapshot('archive')['id'], self.archive.pk)
        path.unlink()
        self.assertEqual(exams.load_current_exam_snapshot('archive')['id'], self.archive.pk)
        self.assert_matches_clean_build()
