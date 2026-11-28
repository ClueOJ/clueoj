"""Exercise batch locks against a real transactional database."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import close_old_connections, connection
from django.test import RequestFactory, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone

from judge.models import (ContestParticipation, Judge, Language, Profile, Submission,
                          SubmissionBatch, SubmissionBatchItem)
from judge.models.tests.util import create_contest, create_contest_problem, create_problem, create_user
from judge.utils.batch_submit import QueueFull, admit_item
from judge.views.problem import ProblemSubmit


@skipUnlessDBFeature('has_select_for_update')
class BatchRaceTests(TransactionTestCase):
    def setUp(self):
        self.admin = create_user(username='batch-race-admin', is_superuser=True)
        self.user = create_user(username='batch-race-user')
        Language.objects.create(key='CPP20', name='C++20', common_name='C++')
        self.problem = create_problem(code='batchrace', is_public=True, allowed_languages=('CPP20',))
        self.contest = create_contest(key='batchrace', is_visible=True)
        self.cp = create_contest_problem(contest=self.contest, problem=self.problem, max_submissions=1)

    def item(self):
        batch = SubmissionBatch.objects.create(created_by=self.admin, contest=self.contest,
                                               expected_count=1, started_at=timezone.now())
        return SubmissionBatchItem.objects.create(batch=batch, username=self.user.username,
            path='sources/batch-race-user/main.cpp', problem_code=self.problem.code, language_key='CPP20',
            source='int main() {}')

    def race(self, *items):
        barrier = Barrier(len(items))
        def run(item):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                try:
                    sub = admit_item(item.pk)
                    return sub.pk if sub else None
                except ValidationError:
                    return None
            finally:
                connection.close()
        with ThreadPoolExecutor(max_workers=len(items)) as pool:
            return list(pool.map(run, items))

    def test_duplicate_delivery_only_creates_one_submission(self):
        item = self.item()
        results = self.race(item, item)
        self.assertEqual(sum(value is not None for value in results), 1)
        self.assertEqual(Submission.objects.count(), 1)

    def test_competing_batches_obey_submission_limit_and_reuse_join(self):
        results = self.race(self.item(), self.item())
        self.assertEqual(sum(value is not None for value in results), 1)
        self.assertEqual(Submission.objects.count(), 1)
        self.assertEqual(ContestParticipation.objects.count(), 1)

    @override_settings(STORAGE_CATALOG_SYNC_ENABLED=False, STREAKS_ENABLED=False)
    def test_web_and_batch_submissions_share_last_pending_slot(self):
        self.cp.max_submissions = None
        self.cp.save()
        self.contest.max_pending_submissions = 3
        self.contest.save()
        participation = ContestParticipation.objects.create(contest=self.contest, user=self.user.profile)
        Profile.objects.filter(pk=self.user.profile.pk).update(current_contest=participation)
        language = Language.objects.get(key='CPP20')
        judge = Judge.objects.create(name='race-judge', auth_key='test-key', online=True)
        judge.runtimes.add(language)
        judge.problems.add(self.problem)

        for kinds in (('web', 'web'), ('batch', 'batch'), ('web', 'batch')):
            with self.subTest(kinds=kinds):
                Submission.objects.update(status='D')
                for _ in range(2):
                    Submission.objects.create(user=self.user.profile, problem=self.problem, language=language)
                items = [self.item(), self.item()]
                barrier = Barrier(2)

                def submit(index):
                    close_old_connections()
                    try:
                        barrier.wait(timeout=10)
                        if kinds[index] == 'batch':
                            try:
                                return admit_item(items[index].pk) is not None
                            except QueueFull:
                                return False
                        request = RequestFactory().post('/', {
                            'language': language.pk, 'source': 'int main() {}',
                        })
                        request.user = self.user
                        request.profile = Profile.objects.get(pk=self.user.profile.pk)
                        request.LANGUAGE_CODE = 'en'
                        request.in_contest = True
                        return ProblemSubmit.as_view()(request, problem=self.problem.code).status_code == 302
                    finally:
                        connection.close()

                with patch('judge.models.submission.Submission.judge'), ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(submit, (0, 1)))
                self.assertEqual(sum(results), 1)
                self.assertEqual(Submission.objects.filter(status='QU').count(), 3)
