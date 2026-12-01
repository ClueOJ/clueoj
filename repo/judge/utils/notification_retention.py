from calendar import monthrange

from django.db.models import Q
from django.utils import timezone

NOTIFICATION_HISTORY_LIMIT = 50
NOTIFICATION_RETENTION_MONTHS = 3
NOTIFICATION_BATCH_SIZE = 500


def expired_notification_filter(now=None, *, months=NOTIFICATION_RETENTION_MONTHS):
    """Match notifications whose calendar-month lifetime has passed."""
    now = now if now is not None else timezone.now()
    year, month_index = divmod(now.year * 12 + now.month - 1 - months, 12)
    month = month_index + 1
    last_day = monthrange(year, month)[1]
    cutoff = now.replace(year=year, month=month, day=min(now.day, last_day))
    if now.day > last_day:
        cutoff = cutoff.replace(hour=23, minute=59, second=59, microsecond=999999)

    expired = Q(created_at__lte=cutoff)
    if now.day == monthrange(now.year, now.month)[1]:
        # Several creation dates can expire on the same last day of a shorter month.
        for day in range(now.day + 1, last_day + 1):
            end = cutoff.replace(day=day)
            start = end.replace(hour=0, minute=0, second=0, microsecond=0)
            expired |= Q(created_at__gte=start, created_at__lte=end)
    return expired


def delete_expired_notifications(queryset, *, months=NOTIFICATION_RETENTION_MONTHS):
    expired = queryset.filter(expired_notification_filter(months=months)).order_by('created_at', 'pk')
    deleted = 0
    while batch := list(expired.values_list('pk', flat=True)[:NOTIFICATION_BATCH_SIZE]):
        deleted += expired.filter(pk__in=batch).delete()[0]
    return deleted


def trim_notification_history(connection, model, recipient_ids, *, limit=NOTIFICATION_HISTORY_LIMIT):
    """Delete overflow from a batch of inboxes while their profile locks are held."""
    table = connection.ops.quote_name(model._meta.db_table)
    placeholders = ', '.join(['%s'] * len(recipient_ids))
    with connection.cursor() as cursor:
        cursor.execute(f"""
            DELETE FROM {table}
            WHERE recipient_id IN ({placeholders}) AND id IN (
                SELECT id FROM (
                    SELECT id, ROW_NUMBER() OVER (
                        PARTITION BY recipient_id ORDER BY created_at DESC, id DESC
                    ) AS history_position
                    FROM {table}
                    WHERE recipient_id IN ({placeholders})
                ) AS ranked
                WHERE history_position > %s
            )
        """, (*recipient_ids, *recipient_ids, limit))
