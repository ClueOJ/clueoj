import logging
from datetime import timedelta
from functools import partial
from itertools import islice
from zoneinfo import ZoneInfo

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _

from judge import event_poster as event
from judge.models import Notification, NotificationDispatch, Organization, Profile
from judge.utils.notification_retention import NOTIFICATION_BATCH_SIZE, trim_notification_history

logger = logging.getLogger(__name__)

ORGANIZATION_NOTIFICATION_DAILY_LIMIT = 20
ORGANIZATION_NOTIFICATION_TIME_ZONE = ZoneInfo('Asia/Ho_Chi_Minh')


def remaining_organization_notification_sends(sender, organization, *, at=None, lock=False):
    local_time = timezone.localtime(timezone.now() if at is None else at, ORGANIZATION_NOTIFICATION_TIME_ZONE)
    start = local_time.replace(hour=0, minute=0, second=0, microsecond=0)
    used = NotificationDispatch.objects.filter(
        sender=sender, organization=organization, sent_count__gt=0,
        created_at__gte=start, created_at__lt=start + timedelta(days=1),
    )
    if lock:
        used = used.select_for_update()
    used_ids = used.values_list('pk', flat=True)[:ORGANIZATION_NOTIFICATION_DAILY_LIMIT]
    return ORGANIZATION_NOTIFICATION_DAILY_LIMIT - len(used_ids)


def broadcast_recipients(sender, *, audience=None):
    audience = Profile.objects.all() if audience is None else audience
    return audience.exclude(user_id=sender.pk)


def resolve_notification_recipients(usernames, *, lock=False, audience=None):
    audience = Profile.objects.all() if audience is None else audience
    queryset = audience.filter(user__username__in=usernames)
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


def send_notification(recipient_ids, *, title, body='', url='', broadcast=False, dispatch=None):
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
                Notification(recipient_id=recipient_id, title=title, body=body, url=url, dispatch=dispatch)
                for recipient_id in batch
            ])
            trim_notification_history(connection, Notification, batch)
        if event.real:
            transaction.on_commit(partial(publish_notification_refresh, recipient_ids, broadcast=broadcast))
    return len(recipient_ids)


@transaction.atomic
def send_admin_notification(sender, *, dispatch_id, usernames, title, body, url, send_to_all=False, organization=None):
    if organization is not None:
        organization = Organization.objects.select_for_update().filter(pk=organization.pk).first()
        if organization is None or not organization.is_paid_plan:
            raise PermissionDenied
        # Lock only the administrator relation here. Recipient profile locks are acquired in PK order.
        if not Organization.admins.through.objects.select_for_update().filter(
            organization_id=organization.pk, profile_id=sender.profile.pk,
        ).exists():
            raise PermissionDenied

    organization_id = organization.pk if organization is not None else None
    dispatch, created = NotificationDispatch.objects.get_or_create(pk=dispatch_id, defaults={
        'sender': sender, 'organization': organization,
        'organization_name': organization.name if organization is not None else '',
    })
    if (dispatch.sender_id != sender.pk or dispatch.organization_id != organization_id or
            (organization is None and dispatch.organization_name)):
        raise PermissionDenied
    if not created:
        return dispatch

    # The organization lock serializes new sends. Use the saved timestamp for the quota day.
    if organization is not None and not remaining_organization_notification_sends(
        sender, organization, at=dispatch.created_at, lock=True,
    ):
        raise ValidationError(_('You have reached the daily organization notification limit.'))

    audience = organization.members.all() if organization is not None else None
    if send_to_all:
        recipient_ids = (broadcast_recipients(sender, audience=audience).order_by('pk')
                         .select_for_update().values_list('pk', flat=True))
    else:
        recipient_ids, dispatch.skipped_usernames = resolve_notification_recipients(usernames, lock=True,
                                                                                   audience=audience)
    dispatch.sent_count = send_notification(
        recipient_ids, title=title, body=body, url=url, broadcast=send_to_all and organization is None,
        dispatch=dispatch if organization is not None else None,
    )
    dispatch.save(update_fields=['skipped_usernames', 'sent_count'])
    return dispatch
