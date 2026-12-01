from uuid import uuid4

from django.contrib import admin
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_http_methods, require_safe

from judge.forms import SendNotificationForm
from judge.models import Notification, NotificationDispatch
from judge.utils.notifications import broadcast_recipients, resolve_notification_recipients, send_admin_notification


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    def has_send_permission(self, request):
        return self.admin_site.has_permission(request) and request.user.has_perm('judge.send_notification')

    has_module_permission = has_send_permission

    def get_model_perms(self, request):
        return {'view': self.has_send_permission(request), 'add': False, 'change': False, 'delete': False}

    def get_urls(self):
        send = self.admin_site.admin_view(self.send_view)
        return [
            path('', send, name='judge_notification_changelist'),
            # The admin theme expects both the changelist and add URLs.
            path('add/', send, name='judge_notification_add'),
            path('sent/<uuid:dispatch_id>/', self.admin_site.admin_view(self.sent_view),
                 name='judge_notification_sent'),
        ]

    def render_form(self, request, form, *, dispatch=None, recipient_count=None, skipped_usernames=()):
        request.current_app = self.admin_site.name
        return TemplateResponse(request, 'admin/judge/notification/send.html', {
            **self.admin_site.each_context(request),
            'title': _('Send notification'),
            'form': form,
            'dispatch': dispatch,
            'recipient_count': recipient_count,
            'skipped_usernames': dispatch.skipped_usernames if dispatch else skipped_usernames,
        })

    @method_decorator(require_http_methods(['GET', 'POST']))
    def send_view(self, request):
        if not self.has_send_permission(request):
            raise PermissionDenied

        if request.method == 'GET':
            return self.render_form(request, SendNotificationForm(initial={'dispatch_id': uuid4()}))

        form = SendNotificationForm(request.POST)
        if form.is_valid():
            if 'preview' in request.POST:
                if form.cleaned_data['send_to_all']:
                    return self.render_form(request, form, recipient_count=broadcast_recipients(request.user).count())
                recipient_ids, skipped_usernames = resolve_notification_recipients(form.cleaned_data['usernames'])
                return self.render_form(request, form, recipient_count=len(recipient_ids),
                                        skipped_usernames=skipped_usernames)
            try:
                dispatch = send_admin_notification(request.user, **form.cleaned_data)
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                return redirect('admin:judge_notification_sent', dispatch_id=dispatch.pk)
        return self.render_form(request, form)

    @method_decorator(require_safe)
    def sent_view(self, request, dispatch_id):
        if not self.has_send_permission(request):
            raise PermissionDenied
        dispatch = get_object_or_404(NotificationDispatch, pk=dispatch_id, sender=request.user,
                                     organization__isnull=True, organization_name='')
        return self.render_form(request, SendNotificationForm(initial={'dispatch_id': uuid4()}), dispatch=dispatch)
