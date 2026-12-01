import logging
from functools import partial
from itertools import islice

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _

from judge import event_poster as event
from judge.models import Notification, NotificationDispatch, Profile
from judge.utils.notification_retention import NOTIFICATION_BATCH_SIZE, trim_notification_history

logger = logging.getLogger(__name__)


def broadcast_recipients(sender):
    return Profile.objects.exclude(user_id=sender.pk)


def resolve_notification_recipients(usernames, *, lock=False):
    queryset = Profile.objects.filter(user__username__in=usernames)
    if lock:
        queryset = queryset.order_by('pk').select_for_update()
    profiles = dict(queryset.values_list('user__username', 'pk'))
    return ([profiles[username] for username in usernames if username in profiles],
            [username for username in usernames if username not in profiles])


def publish_notification_refresh(recipient_ids, *, broadcast):
    channels = (Profile.get_notification_channel(),) if broadcast else (
        Profile.get_notification_channel(recipient_id) for recipient_id in recipient_ids
    )
    for channel in channels:
        try:
            if not event.post(channel, {'type': 'notification'}):
                logger.warning('Could not publish notification refresh.')
        except Exception:
            logger.exception('Could not publish notification refresh.')


def send_notification(recipient_ids, *, title, body='', url='', broadcast=False):
    """Store one in-app notification for each distinct Profile ID."""
    recipient_ids = tuple(sorted(set(recipient_ids)))
    title, url = title.strip(), url.strip()
    if url and (not url.startswith('/') or '\\' in url or not url_has_allowed_host_and_scheme(url, allowed_hosts=set())
                or any(ord(char) < 32 or ord(char) == 127 for char in url)):
        raise ValidationError(_('The notification link must be a path on this site.'))

    Notification(title=title, body=body, url=url).clean_fields(exclude={'recipient', 'created_at'})
    if not recipient_ids:
        return 0

    with transaction.atomic():
        recipients = iter(recipient_ids)
        while batch := list(islice(recipients, NOTIFICATION_BATCH_SIZE)):
            # Serialize sends to each affected inbox, including sends from the CLI.
            list(Profile.objects.filter(pk__in=batch).order_by('pk').select_for_update().values_list('pk', flat=True))
            Notification.objects.bulk_create([
                Notification(recipient_id=recipient_id, title=title, body=body, url=url)
                for recipient_id in batch
            ])
            trim_notification_history(connection, Notification, batch)
        if event.real:
            transaction.on_commit(partial(publish_notification_refresh, recipient_ids, broadcast=broadcast))
    return len(recipient_ids)


@transaction.atomic
def send_admin_notification(sender, *, dispatch_id, usernames, title, body, url, send_to_all=False):
    dispatch, created = NotificationDispatch.objects.get_or_create(pk=dispatch_id, defaults={'sender': sender})
    if dispatch.sender_id != sender.pk:
        raise PermissionDenied
    if not created:
        return dispatch

    if send_to_all:
        recipient_ids = broadcast_recipients(sender).order_by('pk').select_for_update().values_list('pk', flat=True)
    else:
        recipient_ids, dispatch.skipped_usernames = resolve_notification_recipients(usernames, lock=True)
    dispatch.sent_count = send_notification(recipient_ids, title=title, body=body, url=url, broadcast=send_to_all)
    dispatch.save(update_fields=['skipped_usernames', 'sent_count'])
    return dispatch
