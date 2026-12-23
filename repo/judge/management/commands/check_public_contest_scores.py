"""One-time reconciliation of IOI standings after ignoring legacy hidden batches."""
from functools import partial

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Exists, OuterRef

from judge.models import Contest
from judge.tasks.contest import invalidate_contest_ranking
from judge.utils.conservative import invalidate
from judge.utils.contest_results import HIDDEN_BATCH, public_links


class Command(BaseCommand):
    help = ('Compare IOI standings with full visible batch results. Dry run unless --apply is supplied. '
            'Does not dispatch judging, modify submissions, recalculate ratings or award streaks.')

    def add_arguments(self, parser):
        parser.add_argument('--contest', help='Limit to one contest key.')
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        apply = options['apply']
        # The mask may be on a private problem in a mixed contest.
        candidates = (Contest.objects.filter(Exists(public_links().filter(contest_id=OuterRef('pk'))),
                                             format_name='ioi16',
                                             contest_problems__hidden_subtasks__regex=HIDDEN_BATCH)
                      .order_by('pk').distinct())
        if options['contest']:
            candidates = candidates.filter(key=options['contest'])
        checked = changed = 0
        for pk in candidates.values_list('pk', flat=True):
            with transaction.atomic():
                contests = Contest.objects.select_for_update() if apply else Contest.objects
                contest = contests.get(pk=pk)
                if contest.format_name != 'ioi16' or not contest.has_public_problem:
                    continue
                rows = contest.users.filter(is_disqualified=False).order_by('pk')
                if apply:
                    rows = rows.select_for_update()
                differences = 0
                for row in rows.iterator():
                    checked += 1
                    info = contest.format.calculate_participation_info(row)
                    # Only the aggregate is stored as whole seconds. Per-problem times keep fractions.
                    if (row.score, row.cumtime, row.tiebreaker, row.format_data or {}) == (
                            info.score, int(info.cumtime), info.tiebreaker, info.format_data):
                        continue
                    differences += 1
                    if apply:
                        row.recompute_results()
                if differences:
                    changed += differences
                    self.stdout.write('%s: %d differing participation(s)' % (contest.key, differences))
                    if apply:
                        transaction.on_commit(partial(invalidate_contest_ranking, contest.key))
                        transaction.on_commit(partial(invalidate, contest.pk, force=True))
        self.stdout.write('%s: %d checked, %d differing' % ('Applied' if apply else 'Dry run', checked, changed))
