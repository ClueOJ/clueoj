from datetime import date, timedelta

from django.core.cache.backends.locmem import LocMemCache
from django.core.paginator import Paginator
from django.db.models import Exists, F, OuterRef
from django.http import Http404
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.formats import date_format
from django.utils.functional import SimpleLazyObject, cached_property
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache

from judge.middleware import FinalNotFoundResponse
from judge.models import Profile, StreakContribution, StreakEpoch, StreakEvent, StreakRun, Submission
from judge.utils.streaks import STREAK_TIMEZONE_NAME, enabled, results_published, streak_day, uses_dispatch_best
from judge.views.user import UserPage


# The cutover is a one-time operation. Cache only the calendar's read-side date.
_calendar_cache = LocMemCache('streak-calendar-epoch', {})


def build_calendar(year, today, runs):
    first, last = date(year, 1, 1), date(year, 12, 31)
    lengths = {}
    for start, end, length in runs:
        day = max(start, first)
        end = min(end, last)
        while day <= end:
            lengths[day] = length
            day += timedelta(days=1)

    def cell(day, blank):
        length = lengths.get(day, 0) if not blank else 0
        return {'date': day, 'blank': blank, 'kept': length > 0, 'length': length,
                'today': day == today, 'future': day > today}

    weeks, month_labels = [], []
    cursor = first - timedelta(days=first.weekday())
    while cursor <= last:
        days = [cursor + timedelta(days=offset) for offset in range(7)]
        weeks.append([cell(day, day.year != year) for day in days])
        # Numeric month labels stay narrow over the heatmap columns.
        month_labels.append(next((str(day.month) for day in days if day.year == year and day.day == 1), ''))
        cursor += timedelta(days=7)

    return {'weeks': weeks, 'month_labels': month_labels}


@method_decorator(never_cache, name='dispatch')
class UserStreakPage(UserPage):
    template_name = 'user/user-streaks.html'
    include_rating_stats = False

    @cached_property
    def calendar_today(self):
        return streak_day()

    @cached_property
    def calendar_selection(self):
        today = self.calendar_today
        try:
            year = int(self.request.GET.get('year', today.year))
        except ValueError:
            year = today.year
        year = max(1971, min(today.year, year))
        try:
            selected = date.fromisoformat(self.request.GET.get('day', ''))
        except ValueError:
            selected = None
        if selected and (selected.year != year or selected > today):
            selected = None
        return year, selected

    @cached_property
    def first_streak_day(self):
        first_day = _calendar_cache.get('first_day')
        if first_day is None:
            started_at = StreakEpoch.objects.filter(pk=1).values_list('started_at', flat=True).first()
            if started_at is not None:
                first_day = streak_day(started_at)
                _calendar_cache.set('first_day', first_day, timeout=300)
        return first_day

    def dispatch(self, request, *args, **kwargs):
        if not enabled():
            raise Http404
        year, selected = self.calendar_selection
        first_day = self.first_streak_day
        if first_day and (year < first_day.year or (selected and selected < first_day)):
            return FinalNotFoundResponse(_('No streak data yet'), content_type='text/plain; charset=utf-8')
        # Check visibility before UserPage converts a missing user to its friendly message.
        # Neither hidden submissions nor a mere pending publication should set this badge.
        pending = StreakContribution.objects.filter(user=OuterRef('pk'), day_due_at__isnull=False)
        legacy = StreakEvent.objects.filter(
            progress__user=OuterRef('pk'), pending=True, applied=True, available_at__lte=timezone.now(),
            points__gt=F('previous_points'),
        )
        self.calendar_profile = Profile.objects.select_related('user', 'streaksummary').filter(
            user__username=kwargs['user'],
        ).annotate(streak_pending=Exists(pending), legacy_pending=Exists(legacy)).first()
        if self.calendar_profile is not None and self.calendar_profile.is_unlisted:
            raise Http404
        return super().dispatch(request, *args, **kwargs)

    def get_object(self, queryset=None):
        if self.calendar_profile is None:
            raise Http404
        return self.calendar_profile

    def get_title(self):
        return '%s · %s' % (_('Streak'), self.object.display_name)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        profile = self.object
        context['streak_timezone'] = STREAK_TIMEZONE_NAME
        summary = context['streak']
        today = self.calendar_today
        year, selected = self.calendar_selection
        calendar_runs = list(StreakRun.objects.filter(
            user=profile, start__lte=date(year, 12, 31), end__gte=date(year, 1, 1),
        ).order_by('start').values_list('start', 'end', 'length'))
        first_day = self.first_streak_day
        first_year = first_day.year if first_day else 1971
        calendar_month = selected.month if selected else (today.month if year == today.year else 1)
        context.update(calendar_month=calendar_month, year=year, calendar_today=today, calendar_runs=calendar_runs,
                       calendar=SimpleLazyObject(lambda: build_calendar(year, today, calendar_runs)),
                       month_names=[date_format(date(year, month, 1), 'F') for month in range(1, 13)],
                       previous_year=year - 1 if year > first_year else None,
                       next_year=year + 1 if year < today.year else None)
        # Only a confirmed improvement awaiting its award is publicly updating.
        context['dispatch_best'] = uses_dispatch_best(profile.pk)
        context['pending'] = getattr(profile, 'streak_pending', False) or getattr(profile, 'legacy_pending', False)
        runs = Paginator(StreakRun.objects.filter(user=profile).order_by('-start'), 5).get_page(self.request.GET.get('page'))
        context['runs_page'] = runs
        context['streak_runs'] = [{'start': run.start, 'end': run.end, 'length': run.length,
                                  'active': run.end >= today - timedelta(days=1),
                                  'missed': run.end + timedelta(days=1),
                                  'record': run.length == summary['longest']} for run in runs]
        context['selected_day'] = selected
        context['contributions'] = []
        if selected:
            # Recheck current publication at read time; never expose hidden offline results.
            from judge.utils.streaks import eligible_problems
            evidence = list(StreakContribution.objects.filter(user=profile, day=selected, day_due_at__isnull=True)
                            .order_by('submission_id')[:100])
            visible = {s.pk: s for s in Submission.visible.filter(
                user=profile, pk__in=[row.submission_id for row in evidence],
                problem_id__in=eligible_problems().values('pk'),
            ).select_related('problem', 'contest_object') if results_published(s)}
            context['contributions'] = [{'submission': visible[row.submission_id], 'before': row.previous_points,
                                         'after': row.points} for row in evidence if row.submission_id in visible]
        return context
