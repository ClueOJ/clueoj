from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from judge.utils.notification_retention import expired_notification_filter


class NotificationQuerySet(models.QuerySet):
    def unexpired(self):
        return self.exclude(expired_notification_filter())


class Notification(models.Model):
    recipient = models.ForeignKey('Profile', on_delete=models.CASCADE, related_name='notifications')
    dispatch = models.ForeignKey('NotificationDispatch', on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='+')
    title = models.CharField(_('title'), max_length=255)
    body = models.TextField(_('body'), blank=True)
    url = models.CharField(_('target link'), max_length=2048, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    read = models.BooleanField(default=False)

    objects = NotificationQuerySet.as_manager()

    class Meta:
        ordering = ['read', '-created_at', '-id']
        indexes = [
            models.Index(fields=['recipient', 'read', '-created_at', '-id'], name='judge_notif_inbox_idx'),
            models.Index(fields=['created_at'], name='judge_notif_expiry_idx'),
        ]
        permissions = (('send_notification', _('Send notifications')),)
        verbose_name_plural = _('Notifications')


class NotificationDispatch(models.Model):
    id = models.UUIDField(primary_key=True, editable=False)
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='+')
    organization = models.ForeignKey('Organization', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    organization_name = models.CharField(max_length=128, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    sent_count = models.PositiveIntegerField(default=0)
    skipped_usernames = models.JSONField(default=list, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['organization', 'sender', 'created_at'], name='judge_notif_org_sender_day_idx'),
        ]
