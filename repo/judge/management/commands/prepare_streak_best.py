"""Stage unopened offline results before enabling dispatch best for a cohort."""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from judge.models import (Contest, ExamOfflineAttempt, ExamOfflineSubmission, StreakEpoch, StreakEvent,
                          Submission)
from judge.utils.batch_scoring import scoring_dataset


class Command(BaseCommand):
    help = ('Check a streak cutover. Pause admission, grading, reveals and workers before --apply. '
            'Does not enable the new rules or change any earned days.')

    def add_arguments(self, parser):
        group = parser.add_mutually_exclusive_group(required=True)
        group.add_argument('--user', action='append', type=int, dest='users', help='Profile ID. Repeat for a cohort.')
        group.add_argument('--all', action='store_true')
        parser.add_argument('--apply', action='store_true')

    @transaction.atomic
    def handle(self, *args, **options):
        users = options['users']
        if not StreakEpoch.objects.filter(pk=1).exists():
            raise CommandError('Missing streak start marker.')
        blind = Contest.objects.filter(problems__is_public=True).filter(
            Q(offline_mode=True) | Q(has_hidden_subtasks=True)).distinct().count()
        if blind:
            raise CommandError('%d contests with public problems withhold results. Resolve P1.5 first.' % blind)
        running = Submission.objects.filter(status__in=Submission.IN_PROGRESS_GRADING_STATUS)
        events = StreakEvent.objects.filter(pending=True, applied=False)
        attempts = ExamOfflineAttempt.objects.filter(revealed_at=None).exclude(streak_best=True)
        if users:
            running = running.filter(user_id__in=users)
            events = events.filter(progress__user_id__in=users)
            attempts = attempts.filter(user_id__in=users)
        if running.exists():
            raise CommandError('Wait for outstanding judging requests in this cohort.')
        attempts = list(attempts.select_for_update().order_by('pk'))
        attempt_ids = {attempt.pk for attempt in attempts}
        pending = list(events.select_for_update().select_related('progress').order_by('pk'))
        if any(e.contest_id or e.offline_attempt_id not in attempt_ids for e in pending):
            raise CommandError('Unresolved contest or legacy publication. Keep the affected users on old rules.')
        entries = ExamOfflineSubmission.objects.filter(attempt_problem__attempt_id__in=attempt_ids)
        entries = {entry.submission_id: entry for entry in entries.select_related(
            'attempt_problem__attempt', 'submission').order_by('pk')}
        staged = []
        for event in pending:
            entry = entries.get(event.submission_id)
            snapshot = event.snapshot
            if (not entry or entry.attempt_problem.attempt_id != event.offline_attempt_id or
                    entry.attempt_problem.attempt.user_id != event.progress.user_id or
                    entry.attempt_problem.problem_id != event.progress.problem_id or
                    not entry.submission.offline_hidden or entry.streak_result is not None or
                    snapshot.get('generation') != event.progress.generation or snapshot.get('result') is None):
                raise CommandError('Inconsistent offline snapshot for event %s.' % event.pk)
            entry.streak_result = {'generation': event.progress.generation, 'result': snapshot['result']}
            staged.append(entry)
        for entry in entries.values():
            sub = entry.submission
            meta = (sub.batch_scoring or {}).get('streak', {})
            if sub.status == 'D' and (meta.get('eligible') or sub.rejudged_date) and entry.streak_result is None:
                if scoring_dataset(sub) == 'full':
                    raise CommandError('Missing initial offline snapshot for submission %s.' % sub.pk)
        self.stdout.write('%d unopened attempts, %d initial results.' % (len(attempts), len(staged)))
        if not options['apply']:
            self.stdout.write('Dry run. No changes.')
            return
        if staged:
            ExamOfflineSubmission.objects.bulk_update(staged, ['streak_result'], batch_size=250)
            changed = events.filter(pk__in=[event.pk for event in pending]).update(pending=False)
            if changed != len(pending):
                raise CommandError('Pending work changed. Retry the entire cohort.')
        ExamOfflineAttempt.objects.filter(pk__in=attempt_ids).update(streak_best=True)
        self.stdout.write('Offline handoff committed on successful exit. Keep this cohort on the compatible reader.')
