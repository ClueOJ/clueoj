from uuid import uuid4

from django import forms
from django.contrib import admin
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_http_methods, require_safe

from judge.models import Notification, NotificationDispatch
from judge.utils.notifications import broadcast_recipients, resolve_notification_recipients, send_admin_notification


class SendNotificationForm(forms.Form):
    dispatch_id = forms.UUIDField(widget=forms.HiddenInput)
    send_to_all = forms.BooleanField(
        label=_('Send to all accounts except yourself'),
        help_text=_('This option ignores the username list.'),
        required=False,
    )
    usernames = forms.CharField(
        label=_('Usernames'),
        help_text=_('Enter one username per line. Unknown usernames will be skipped.'),
        required=False,
        widget=forms.Textarea(attrs={
            'rows': 8, 'class': 'vLargeTextField', 'spellcheck': 'false', 'autocapitalize': 'none',
            'aria-describedby': 'id_usernames_help',
        }),
    )
    title = forms.CharField(label=_('Title'), max_length=255, widget=forms.TextInput(attrs={'class': 'vTextField'}))
    body = forms.CharField(label=_('Content'), required=False,
                           widget=forms.Textarea(attrs={'rows': 5, 'class': 'vLargeTextField'}))
    url = forms.CharField(label=_('Internal link'), max_length=2048, required=False,
                          widget=forms.TextInput(attrs={'class': 'vTextField', 'placeholder': '/problems/'}))

    def clean_usernames(self):
        usernames = [line.strip() for line in self.cleaned_data['usernames'].splitlines()]
        return list(dict.fromkeys(username for username in usernames if username))

    def clean(self):
        cleaned_data = super().clean()
        if not cleaned_data.get('send_to_all') and cleaned_data.get('usernames') == []:
            self.add_error('usernames', _('Enter at least one username.'))
        return cleaned_data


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
        dispatch = get_object_or_404(NotificationDispatch, pk=dispatch_id, sender=request.user)
        return self.render_form(request, SendNotificationForm(initial={'dispatch_id': uuid4()}), dispatch=dispatch)
