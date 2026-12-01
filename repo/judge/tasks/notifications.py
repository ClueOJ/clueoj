from celery import shared_task

from judge import event_poster as event
from judge.models import Notification
from judge.utils.notification_retention import delete_expired_notifications
from judge.utils.notifications import publish_notification_refresh


@shared_task(ignore_result=True)
def expire_notifications():
    deleted = delete_expired_notifications(Notification.objects.all())
    if deleted and event.real:
        publish_notification_refresh((), broadcast=True)
    return deleted
