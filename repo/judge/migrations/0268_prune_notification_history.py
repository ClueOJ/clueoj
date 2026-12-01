from itertools import islice

from django.db import migrations
from django.db.models import Count

from judge.utils.notification_retention import delete_expired_notifications, trim_notification_history


def prune_existing_notifications(apps, schema_editor):
    notification = apps.get_model('judge', 'Notification')
    connection = schema_editor.connection
    notifications = notification.objects.using(connection.alias)
    delete_expired_notifications(notifications, months=3)

    overflow = (notifications.order_by('recipient_id').values_list('recipient_id', flat=True)
                .annotate(total=Count('pk')).filter(total__gt=50))
    recipient_ids = iter(list(overflow))
    while batch := list(islice(recipient_ids, 500)):
        trim_notification_history(connection, notification, batch, limit=50)


class Migration(migrations.Migration):
    dependencies = [('judge', '0267_notification_expiry_index')]

    operations = [migrations.RunPython(prune_existing_notifications, migrations.RunPython.noop)]
