from uuid import uuid4

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import ValidationError
from django.shortcuts import redirect, render
from django.utils.decorators import method_decorator
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.generic import View

from judge.forms import FREE_ORGANIZATION_PLAN_MESSAGE, SendNotificationForm
from judge.models import NotificationDispatch
from judge.utils.notifications import (ORGANIZATION_NOTIFICATION_DAILY_LIMIT, broadcast_recipients,
                                       remaining_organization_notification_sends, resolve_notification_recipients,
                                       send_admin_notification)
from judge.utils.views import generic_message
from judge.views.organization import AdminOrganizationMixin


@method_decorator(never_cache, name='dispatch')
class OrganizationNotificationView(LoginRequiredMixin, AdminOrganizationMixin, View):
    preview_only = False
    http_method_names = ['get', 'post', 'head', 'options']

    def can_edit_organization(self, org=None):
        org = self.organization if org is None else org
        return self.request.user.is_authenticated and org.is_admin(self.request.profile)

    def can_access_this_view(self):
        return super().can_access_this_view() and self.organization.is_paid_plan

    def generate_error_message(self, request):
        if self.can_edit_organization() and not self.organization.is_paid_plan:
            return generic_message(request, _('Paid organization feature'), FREE_ORGANIZATION_PLAN_MESSAGE, status=403)
        return super().generate_error_message(request)

    def page(self, form, *, dispatch=None, recipient_count=None, skipped_usernames=()):
        return render(self.request, 'organization/send-notification.html', {
            'title': _('Send notification to %(organization)s') % {'organization': self.organization.name},
            'organization': self.organization,
            'form': form,
            'dispatch': dispatch,
            'recipient_count': recipient_count,
            'skipped_usernames': dispatch.skipped_usernames if dispatch else skipped_usernames,
            'remaining_sends': remaining_organization_notification_sends(self.request.user, self.organization),
            'daily_limit': ORGANIZATION_NOTIFICATION_DAILY_LIMIT,
        })

    def get(self, request, dispatch_id=None, **kwargs):
        dispatch = None
        if dispatch_id is not None:
            dispatch = NotificationDispatch.objects.filter(pk=dispatch_id, sender=request.user,
                                                           organization=self.organization).first()
            if dispatch is None:
                return generic_message(request, _('Send notification'), _('Notification dispatch not found.'),
                                       status=404)
        return self.page(SendNotificationForm(organization=True, initial={'dispatch_id': uuid4()}), dispatch=dispatch)

    def post(self, request, **kwargs):
        form = SendNotificationForm(request.POST, organization=True)
        if not form.is_valid():
            return self.page(form)

        if self.preview_only:
            audience = self.organization.members.all()
            if form.cleaned_data['send_to_all']:
                return self.page(form, recipient_count=broadcast_recipients(request.user, audience=audience).count())
            recipient_ids, skipped = resolve_notification_recipients(form.cleaned_data['usernames'], audience=audience)
            return self.page(form, recipient_count=len(recipient_ids), skipped_usernames=skipped)

        try:
            dispatch = send_admin_notification(request.user, organization=self.organization, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, exc)
            return self.page(form)
        return redirect('organization_notification_sent', slug=self.organization.slug, dispatch_id=dispatch.pk)
