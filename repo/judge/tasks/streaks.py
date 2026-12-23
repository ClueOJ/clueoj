import logging
from collections import defaultdict
from datetime import timedelta
from time import monotonic

from celery import shared_task
from django.conf import settings
from django.db.models.functions import Coalesce
from django.utils import timezone

from judge.models import StreakContribution, StreakEvent
from judge.utils.streak_best import prune_waiting_results
from judge.utils.streaks import award_pending_days, enabled, process_event, ready_streak_events

logger = logging.getLogger(__name__)


@shared_task(ignore_result=True)
def drain_streak_work():
    if not enabled():
        return 0
    deadline = monotonic() + getattr(settings, 'STREAKS_WORK_SECONDS', 10)
    limit = getattr(settings, 'STREAKS_BATCH_SIZE', 50)
    groups = defaultdict(list)
    for pk, user_id in (StreakContribution.objects.filter(day_due_at__lte=timezone.now()).order_by('day_due_at', 'pk')
                        .values_list('pk', 'user_id')[:limit]):
        groups[user_id].append(pk)
    done = 0
    for user_id, ids in groups.items():
        try:
            done += award_pending_days(user_id, ids)
        except Exception:
            StreakContribution.objects.filter(pk__in=ids, day_due_at__isnull=False).update(
                day_due_at=timezone.now() + timedelta(seconds=30))
            logger.exception('Could not project streak days for user %s', user_id)
        if monotonic() >= deadline:
            return done
    prune_waiting_results(limit)
    # Publication is checked again inside process_event before applying score changes.
    ids = list(ready_streak_events(timezone.now()).annotate(ready_at=Coalesce('retry_at', 'available_at'))
        .order_by('ready_at', 'id')
        .values_list('id', flat=True)[:limit])
    for event_id in ids:
        try:
            done += bool(process_event(event_id))
        except Exception:
            # Leave durable work pending. A failed event must not starve the queue.
            state = StreakEvent.objects.filter(pk=event_id).first()
            if state:
                state.failures += 1
                state.retry_at = timezone.now() + timedelta(seconds=min(3600, 15 * 2 ** min(state.failures, 8)))
                state.save(update_fields=['failures', 'retry_at'])
            logger.exception('Streak achievement processing failed for work item %s', event_id)
        if monotonic() >= deadline:
            break
    return done
