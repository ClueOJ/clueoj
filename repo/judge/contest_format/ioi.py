from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _, gettext_lazy, ngettext

from judge.contest_format.registry import register_contest_format
from judge.contest_format.vnoj import ParticipationInfo, VNOJContestFormat
from judge.timezone import from_database_time


@register_contest_format('ioi16')
class IOIContestFormat(VNOJContestFormat):
    name = gettext_lazy('IOI')
    supports_scoreboard_freeze = False
    config_defaults = {'cumtime': False}
    """
        cumtime: Specify True if time penalties are to be computed. Defaults to False.
    """

    @classmethod
    def validate(cls, config):
        if config is not None and not isinstance(config, dict):
            raise ValidationError('IOI-styled contest expects no config or dict as config')
        super().validate(config)

    @property
    def uses_time(self):
        return self.config['cumtime']

    @property
    def has_hidden_subtasks(self):
        # Return based on contest or override the class-level value
        return self.contest.has_hidden_subtasks if hasattr(self.contest, 'has_hidden_subtasks') else True

    def get_hidden_subtasks(self):
        queryset = self.contest.contest_problems.values_list("id", "hidden_subtasks")
        res = {}
        for problem_id, hidden_subtasks in queryset:
            subtasks = set()
            if hidden_subtasks:
                hidden_subtasks = hidden_subtasks.split(",")
                for i in hidden_subtasks:
                    try:
                        number = int(i)
                        if number > 0:
                            subtasks.add(number)
                    except ValueError:
                        pass
            res[str(problem_id)] = subtasks
        return res

    def get_results_by_subtask(self, participation, include_frozen=False):
        from judge.contest_format.batch_results import contest_batch_results
        return contest_batch_results(participation)

    def calculate_participation_info(self, participation, frozen=False) -> ParticipationInfo:
        cumtime = 0
        score = 0
        format_data = {}

        hidden_subtasks = self.get_hidden_subtasks()

        for problem_id, problem_points, time, subtask, subtask_points, subtask_total in self.get_results_by_subtask(participation, False):
            problem_id = str(problem_id)
            time = from_database_time(time)
            elapsed = (time - participation.start).total_seconds() if self.uses_time else 0

            if format_data.get(problem_id) is None:
                format_data[problem_id] = {'points': 0, 'time': 0}
            if (subtask not in hidden_subtasks.get(problem_id, set())):
                format_data[problem_id]['points'] += subtask_points
                format_data[problem_id]['time'] = max(elapsed, format_data[problem_id]['time'])

        for problem_data in format_data.values():
            points = problem_data['points']
            if self.uses_time and points:
                cumtime += problem_data['time']
            score += points

        return ParticipationInfo(
            cumtime=max(cumtime, 0),
            score=round(score, self.contest.points_precision),
            tiebreaker=0,
            format_data=format_data,
        )

    def get_short_form_display(self):
        yield _('The maximum score for each problem batch will be used.')

        if self.config['cumtime']:
            yield _('Ties will be broken by the sum of the last score altering submission time on problems with a '
                    'non-zero score.')
        else:
            yield _('Ties by score will **not** be broken.')
        if self.contest.frozen_last_minutes:
            yield ngettext(
                'The scoreboard will be frozen in the **last %d minute**.',
                'The scoreboard will be frozen in the **last %d minutes**.',
                self.contest.frozen_last_minutes,
            ) % self.contest.frozen_last_minutes
        if self.contest.has_hidden_subtasks:
            yield _('The contest will use hidden subtasks system.')
