from collections import Counter

from django.core.management.base import BaseCommand, CommandError

from judge.models import Problem, ProblemData, ProblemDataManifest, ProblemTestDataUsage
from judge.utils.problem_data import problem_data_lock
from judge.utils.problem_test_data_usage import save_test_data_usage
from judge.utils.test_data_lock import locked_problem


class Command(BaseCommand):
    help = 'Fill missing test-data sizes from ClueOJ manifests or local files.'

    def add_arguments(self, parser):
        parser.add_argument('--problem', help='Limit the backfill to one problem code.')

    def handle(self, *args, **options):
        roots = Problem.objects.filter(mirror_of__isnull=True, is_manually_managed=False).exclude(
            external_problem__is_active=True,
        )
        if options['problem']:
            roots = roots.filter(code=options['problem'])
            if not roots.exists():
                raise CommandError('A managed root problem with this code was not found.')
        roots = roots.filter(test_data_usage__isnull=True).order_by('pk')
        counts = Counter()
        for problem_id in roots.values_list('pk', flat=True).iterator(chunk_size=500):
            try:
                counts[self.backfill(problem_id)] += 1
            except TimeoutError:
                counts['busy'] += 1
        self.stdout.write(
            'Recorded: %(recorded)d. Missing data: %(missing)d. Editing: %(editing)d. '
            'Busy: %(busy)d. Skipped: %(skipped)d.' % counts,
        )

    def backfill(self, problem_id):
        try:
            with locked_problem(problem_id) as problem:
                if problem.is_mirror or problem.is_manually_managed or problem.has_external_problem or \
                        ProblemTestDataUsage.objects.filter(problem_id=problem_id).exists():
                    return 'skipped'
                data = ProblemData.objects.filter(problem=problem).first()
                if data and data.tests_applied_empty:
                    return 'recorded' if save_test_data_usage(problem, data) else 'missing'
                if not problem.is_locked:
                    return 'editing'
                if data is None:
                    return 'missing'
                manifest = ProblemDataManifest.objects.filter(
                    problem=problem,
                ).exclude(sha256='').values_list('manifest', flat=True).first()
                if manifest and save_test_data_usage(problem, data, manifest):
                    return 'recorded'
                with problem_data_lock('problem:%s' % problem_id, timeout=0):
                    return 'recorded' if save_test_data_usage(problem, data) else 'missing'
        except Problem.DoesNotExist:
            return 'skipped'
