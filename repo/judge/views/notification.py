from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.generic import ListView, View

from judge.utils.views import DiggPaginatorMixin, TitleMixin, paginate_query_context


def _status(value):
    return value if value in ('read', 'unread') else 'all'


@method_decorator(never_cache, name='dispatch')
class NotificationMixin(LoginRequiredMixin):
    def inbox(self):
        return self.request.profile.notifications.unexpired()


class NotificationList(NotificationMixin, TitleMixin, DiggPaginatorMixin, ListView):
    title = _('Notifications')
    template_name = 'notification/list.html'
    context_object_name = 'notifications'
    paginate_by = 50

    def get_queryset(self):
        queryset = self.inbox().select_related('dispatch')
        status = _status(self.request.GET.get('status'))
        if status != 'all':
            queryset = queryset.filter(read=status == 'read')
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['status'] = _status(self.request.GET.get('status'))
        context.update(paginate_query_context(self.request))
        return context


class NotificationDropdown(NotificationMixin, View):
    def get(self, request):
        unread = self.inbox().filter(read=False)
        return JsonResponse({
            'items_html': render_to_string('notification/items.html', {
                'notifications': unread.select_related('dispatch')[:10],
            }, request=request),
            'unread_count': request.profile.unread_notification_count,
        })


class NotificationMarkRead(NotificationMixin, View):
    def post(self, request):
        queryset = self.inbox()
        if request.POST.get('all') == '1':
            queryset.filter(read=False).update(read=True)
        else:
            try:
                notification_id = int(request.POST.get('id', ''))
            except ValueError:
                return HttpResponseBadRequest()
            if not queryset.filter(pk=notification_id).update(read=True):
                raise Http404

        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return HttpResponse(status=204)
        status = _status(request.POST.get('status'))
        return redirect(f"{reverse('notification_list')}?status={status}")
