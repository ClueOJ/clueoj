from functools import cached_property

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.contrib.auth.models import Group, Permission
from django.core import signing
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.core.management.base import CommandError
from django.core.paginator import EmptyPage
from django.db import connections, transaction
from django.db.models import Case, CharField, Count, FilteredRelation, Max, Q, Sum, When
from django.db.models.expressions import F, Value
from django.db.models.functions import Coalesce
from django.forms import Form, modelformset_factory
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.text import slugify
from django.utils.translation import gettext as _, gettext_lazy, ngettext
from django.views.generic import CreateView, DetailView, FormView, ListView, UpdateView, View
from django.views.generic.detail import SingleObjectMixin, SingleObjectTemplateResponseMixin
from reversion import revisions

from judge.forms import FREE_ORGANIZATION_PLAN_MESSAGE, OrganizationForm
from judge.models import BlogPost, Comment, Contest, Language, Organization, OrganizationRequest, \
    Problem, Profile, StorageProblemUsage, StorageSystemStatus
from judge.tasks import on_new_problem
from judge.utils.infinite_paginator import InfinitePage, InfinitePaginationMixin
from judge.utils.organization import default_paid_until, get_organization_code_prefix, organization_today
from judge.utils.polygon_import import import_polygon_package
from judge.utils.ranker import ranker
from judge.utils.views import DiggPaginatorMixin, QueryStringSortMixin, TitleMixin, generic_message
from judge.views.blog import BlogPostCreate, PostListBase
from judge.views.contests import ContestList, CreateContest
from judge.views.problem import ProblemCreate, ProblemImportPolygon, ProblemList
from judge.views.submission import SubmissionsListBase

__all__ = ['OrganizationList', 'OrganizationHome', 'OrganizationUsers', 'OrganizationMembershipChange',
           'JoinOrganization', 'LeaveOrganization', 'EditOrganization', 'RequestJoinOrganization',
           'OrganizationRequestDetail', 'OrganizationRequestView', 'OrganizationRequestLog',
           'KickUserWidgetView', 'ProblemImportPolygonOrganization', 'FreeOrganizationList']


class OrganizationMixin(object):
    model = Organization

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['organization'] = self.organization
        context['logo_override_image'] = self.organization.logo_override_image
        context['meta_description'] = self.organization.about[:settings.DESCRIPTION_MAX_LENGTH]
        return context

    @cached_property
    def organization(self):
        return get_object_or_404(Organization, slug=self.kwargs['slug'])

    def dispatch(self, request, *args, **kwargs):
        if 'slug' not in kwargs:
            raise ImproperlyConfigured('Must pass a slug')

        try:
            self.object = self.organization

            # block the user from viewing other orgs in the subdomain
            if self.is_in_organization_subdomain() and self.organization.pk != self.request.organization.pk:
                return generic_message(request, _('Cannot view other organizations'),
                                       _('You cannot view other organizations'), status=403)

            return super(OrganizationMixin, self).dispatch(request, *args, **kwargs)
        except Http404:
            slug = kwargs.get('slug', None)
            if slug:
                return generic_message(request, _('No such organization'),
                                       _('Could not find an organization with the key "%s".') % slug)
            else:
                return generic_message(request, _('No such organization'),
                                       _('Could not find such organization.'))

    def can_edit_organization(self, org=None):
        if org is None:
            org = self.organization
        if not self.request.user.is_authenticated:
            return False
        return org.is_admin(self.request.profile) or self.request.user.has_perm('judge.edit_all_organization')

    def is_in_organization_subdomain(self):
        return hasattr(self.request, 'organization')


# Use this mixin to mark a view is public for all users, including non-members
class PublicOrganizationMixin(OrganizationMixin):
    pass


# Use this mixin to mark a view is private for members only
class PrivateOrganizationMixin(OrganizationMixin):
    # If the user has at least one of the following permissions,
    # they can access the private data even if they are not in the org
    permission_bypass = []

    # Override this method to customize the permission check
    def can_access_this_view(self):
        if self.request.user.is_authenticated:
            if self.request.profile in self.organization:
                return True
            if any(self.request.user.has_perm(perm) for perm in self.permission_bypass):
                return True
        return False

    def generate_error_message(self, request):
        return generic_message(request,
                               _("Cannot view organization's private data"),
                               _('You must join the organization to view its private data.'))

    def dispatch(self, request, *args, **kwargs):
        if not self.can_access_this_view():
            return self.generate_error_message(request)

        return super(PrivateOrganizationMixin, self).dispatch(request, *args, **kwargs)


# Use this mixin to ensure that the user is an admin of the organization
class AdminOrganizationMixin(PrivateOrganizationMixin):
    def can_access_this_view(self):
        return self.can_edit_organization()

    def generate_error_message(self, request):
        return generic_message(request, _("Can't edit organization"),
                               _('You are not allowed to edit this organization.'), status=403)


class PaidOrganizationFeatureMixin(AdminOrganizationMixin):
    def can_access_this_view(self):
        return super(PaidOrganizationFeatureMixin, self).can_access_this_view() and \
            self.organization.can_upload_problem()

    def generate_error_message(self, request):
        if self.can_edit_organization() and not self.organization.can_upload_problem():
            return generic_message(request, _('Free organization plan'), FREE_ORGANIZATION_PLAN_MESSAGE, status=403)
        return super(PaidOrganizationFeatureMixin, self).generate_error_message(request)


class BaseOrganizationListView(PublicOrganizationMixin, ListView):
    model = None
    context_object_name = None

    def get_object(self, queryset=None):
        if queryset is None:
            return self.organization
        return super(BaseOrganizationListView, self).get_object(queryset)


class OrganizationList(TitleMixin, ListView):
    model = Organization
    context_object_name = 'organizations'
    template_name = 'organization/list.html'
    title = gettext_lazy('Organizations')

    def get_queryset(self):
        queryset = Organization.objects.filter(is_unlisted=False)
        if self.request.user.is_superuser:
            return queryset.filter(Organization.paid_plan_filter())
        if self.request.user.is_authenticated:
            profile = self.request.profile
            return Organization.objects.filter(
                Q(is_unlisted=False) |
                Q(id__in=profile.organizations.values('id')) |
                Q(creator=profile),
            ).distinct()
        return queryset

    def get_context_data(self, **kwargs):
        context = super(OrganizationList, self).get_context_data(**kwargs)
        context['tab'] = 'organizations'
        context['all_organizations_title'] = _('All organizations')
        context['your_organizations'] = Organization.objects.none()
        if self.request.user.is_authenticated:
            if self.request.user.is_superuser:
                context['all_organizations_title'] = _('All paid organizations')
                context['your_organizations'] = self.request.profile.organizations.filter(Organization.paid_plan_filter())
            else:
                profile = self.request.profile
                context['your_organizations'] = Organization.objects.filter(
                    Q(id__in=profile.organizations.values('id')) | Q(creator=profile),
                ).distinct()
        return context


class FreeOrganizationList(LoginRequiredMixin, TitleMixin, ListView):
    model = Organization
    context_object_name = 'organizations'
    template_name = 'organization/list.html'
    title = gettext_lazy('Free organizations')

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not request.user.is_superuser:
            return generic_message(request, _('No such organization'), _('Could not find such organization.'), status=403)
        return super(FreeOrganizationList, self).dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return Organization.objects.filter(Organization.free_plan_filter())

    def get_context_data(self, **kwargs):
        context = super(FreeOrganizationList, self).get_context_data(**kwargs)
        context['tab'] = 'free-organizations'
        context['all_organizations_title'] = _('All free organizations')
        context['your_organizations'] = self.request.profile.organizations.filter(Organization.free_plan_filter())
        return context


class OrganizationUsers(QueryStringSortMixin, DiggPaginatorMixin, BaseOrganizationListView):
    template_name = 'organization/users.html'
    all_sorts = frozenset(('points', 'problem_count', 'rating', 'performance_points'))
    default_desc = all_sorts
    default_sort = '-performance_points'
    paginate_by = 100
    context_object_name = 'users'

    def get_queryset(self):
        return self.object.members.filter(is_unlisted=False).order_by(self.order) \
            .select_related('user', 'display_badge').defer('about', 'user_script', 'notes')

    def get_context_data(self, **kwargs):
        context = super(OrganizationUsers, self).get_context_data(**kwargs)
        if not self.is_in_organization_subdomain():
            context['title'] = self.organization.name
        else:
            context['title'] = _('Members')
        context['users'] = ranker(context['users'])
        context['partial'] = True
        context['is_admin'] = self.can_edit_organization()
        context['kick_url'] = reverse('organization_user_kick', args=[self.object.slug])
        context['first_page_href'] = '.'
        context.update(self.get_sort_context())
        context.update(self.get_sort_paginate_context())
        return context


class OrganizationMembersForm(Form):
    usernames = forms.CharField(
        label=gettext_lazy('Usernames'), max_length=100000,
        widget=forms.Textarea(attrs={'rows': 12, 'style': 'width:100%'}),
        help_text=gettext_lazy('Enter one username per line. Blank lines are ignored.'),
    )


class OrganizationAddMembers(LoginRequiredMixin, AdminOrganizationMixin, View):
    template_name = 'organization/add-members.html'
    signing_salt = 'organization-add-members'
    title_format = gettext_lazy('Add members to %s')

    def can_access_this_view(self):
        return super().can_access_this_view() and self.organization.is_paid_plan

    def generate_error_message(self, request):
        if self.can_edit_organization() and not self.organization.is_paid_plan:
            return generic_message(
                request, gettext_lazy('Paid organization feature'),
                gettext_lazy('Bulk member management is only available to paid organizations.'), status=403,
            )
        return super().generate_error_message(request)

    def page(self, form, **kwargs):
        return render(self.request, self.template_name, {
            'organization': self.organization,
            'title': self.title_format % self.organization.name,
            'form': form,
            'member_count': self.organization.members.count(),
            'member_limit': self.organization.get_member_limit(),
            **kwargs,
        })

    def get(self, request, *args, **kwargs):
        return self.page(OrganizationMembersForm())

    def post(self, request, *args, **kwargs):
        if request.POST.get('action') == 'confirm':
            return self.confirm(request)
        form = OrganizationMembersForm(request.POST)
        if not form.is_valid():
            return self.page(form)
        usernames = [line.strip() for line in form.cleaned_data['usernames'].splitlines() if line.strip()]
        # Count input lines before querying users, including repeated/nonexistent usernames.
        limit = self.organization.get_member_limit()
        current = self.organization.members.count()
        if limit is not None and current + len(usernames) > limit:
            form.add_error('usernames', gettext_lazy('%d lines + %d current members exceed the limit of %d. Reduce the number of lines before checking accounts.') % (len(usernames), current, limit))
            return self.page(form)
        profiles = {p.user.username: p for p in Profile.objects.filter(
            user__username__in=usernames).select_related('user')}
        member_ids = set(self.organization.members.values_list('pk', flat=True))
        candidates, missing, existing, duplicates = [], [], [], []
        seen = set()
        for username in usernames:
            if username in seen:
                duplicates.append(username)
                continue
            seen.add(username)
            profile = profiles.get(username)
            if profile is None:
                missing.append(username)
            elif profile.pk in member_ids:
                existing.append(username)
            else:
                candidates.append(profile)
        token = signing.dumps({'org': self.organization.pk, 'actor': request.user.pk,
                               'ids': [p.pk for p in candidates]}, salt=self.signing_salt)
        return self.page(form, preview=True, candidates=candidates, missing=missing,
                         existing=existing, duplicates=duplicates, token=token)

    def confirm(self, request):
        form = OrganizationMembersForm()
        try:
            data = signing.loads(request.POST.get('token', ''), salt=self.signing_salt, max_age=1800)
            if data['org'] != self.organization.pk or data['actor'] != request.user.pk:
                raise signing.BadSignature()
        except signing.BadSignature:
            messages.error(request, gettext_lazy('The confirmation is invalid or expired. Please check the list again.'))
            return self.page(form)
        with transaction.atomic():
            org = Organization.objects.select_for_update().get(pk=self.organization.pk)
            profiles = list(Profile.objects.filter(pk__in=data['ids']).exclude(
                organizations=org).select_related('user').order_by('user__username'))
            limit = org.get_member_limit()
            if limit is not None and org.members.count() + len(profiles) > limit:
                messages.error(request, gettext_lazy('Available capacity has changed; the member limit would be exceeded. Please check the list again.'))
                return self.page(form)
            org.members.add(*profiles)
        if profiles:
            messages.success(request, gettext_lazy('Added %d members: %s') % (
                len(profiles), ', '.join(p.user.username for p in profiles)))
        else:
            messages.info(request, gettext_lazy('No new members to add. The accounts are already members or no longer exist.'))
        return HttpResponseRedirect(org.get_users_url())


class OrganizationRemoveMembers(OrganizationAddMembers):
    template_name = 'organization/remove-members.html'
    signing_salt = 'organization-remove-members'
    title_format = gettext_lazy('Remove members from %s')

    def post(self, request, *args, **kwargs):
        if request.POST.get('action') == 'confirm':
            return self.confirm(request)
        form = OrganizationMembersForm(request.POST)
        if not form.is_valid():
            return self.page(form)
        usernames = [line.strip() for line in form.cleaned_data['usernames'].splitlines() if line.strip()]
        profiles = {p.user.username: p for p in Profile.objects.filter(
            user__username__in=usernames).select_related('user')}
        member_ids = set(self.organization.members.values_list('pk', flat=True))
        admin_ids = set(self.organization.admins.values_list('pk', flat=True))
        candidates, missing, nonmembers, protected, duplicates = [], [], [], [], []
        seen = set()
        for username in usernames:
            if username in seen:
                duplicates.append(username)
                continue
            seen.add(username)
            profile = profiles.get(username)
            if profile is None:
                missing.append(username)
            elif profile.pk in admin_ids:
                protected.append(username)
            elif profile.pk not in member_ids:
                nonmembers.append(username)
            else:
                candidates.append(profile)
        token = signing.dumps({'org': self.organization.pk, 'actor': request.user.pk,
                               'ids': [p.pk for p in candidates]}, salt=self.signing_salt)
        return self.page(form, preview=True, candidates=candidates, missing=missing,
                         nonmembers=nonmembers, protected=protected, duplicates=duplicates, token=token)

    def confirm(self, request):
        form = OrganizationMembersForm()
        try:
            data = signing.loads(request.POST.get('token', ''), salt=self.signing_salt, max_age=1800)
            if data['org'] != self.organization.pk or data['actor'] != request.user.pk:
                raise signing.BadSignature()
        except signing.BadSignature:
            messages.error(request, gettext_lazy('The confirmation is invalid or expired. Please check the list again.'))
            return self.page(form)
        with transaction.atomic():
            org = Organization.objects.select_for_update().get(pk=self.organization.pk)
            profiles = list(org.members.filter(pk__in=data['ids']).exclude(
                pk__in=org.admins.values('pk')).select_related('user').order_by('user__username'))
            org.members.remove(*profiles)
        if profiles:
            messages.success(request, gettext_lazy('Removed %d members from the organization: %s') % (
                len(profiles), ', '.join(p.user.username for p in profiles)))
        else:
            messages.info(request, gettext_lazy('No members were removed.'))
        skipped = len(data['ids']) - len(profiles)
        if skipped:
            messages.warning(request, gettext_lazy('Skipped %d accounts that are no longer members or are now administrators.') % skipped)
        return HttpResponseRedirect(org.get_users_url())


class OrganizationTemporaryExtension(LoginRequiredMixin, AdminOrganizationMixin, View):
    def post(self, request, *args, **kwargs):
        with transaction.atomic():
            org = Organization.objects.select_for_update().get(pk=self.organization.pk)
            if not org.can_extend_temporarily:
                return generic_message(request, gettext_lazy('Temporary extension unavailable'),
                                       gettext_lazy('The plan is still active or no temporary extension is available.'), status=403)
            # Three calendar days in UTC+7, including the activation day.
            org.temporary_paid_until = organization_today() + timezone.timedelta(days=2)
            org.temporary_extension_available = False
            org.save(update_fields=['temporary_paid_until', 'temporary_extension_available'])
        messages.success(request, gettext_lazy('Temporary access is active through %s.') % org.temporary_paid_until.strftime('%d/%m/%Y'))
        return HttpResponseRedirect(org.get_absolute_url())


class OrganizationMembershipChange(LoginRequiredMixin, PublicOrganizationMixin, SingleObjectMixin, View):
    def post(self, request, *args, **kwargs):
        org = self.get_object()
        response = self.handle(request, org, request.profile)
        if response is not None:
            return response
        return HttpResponseRedirect(org.get_absolute_url())

    def handle(self, request, org, profile):
        raise NotImplementedError()


class JoinOrganization(OrganizationMembershipChange):
    def handle(self, request, org, profile):
        if profile.organizations.filter(id=org.id).exists():
            return generic_message(request, _('Joining organization'), _('You are already in the organization.'))

        if not org.is_open:
            return generic_message(request, _('Joining organization'), _('This organization is not open.'))

        max_orgs = settings.DMOJ_USER_MAX_ORGANIZATION_COUNT
        if profile.organizations.filter(is_open=True).count() >= max_orgs:
            return generic_message(
                request, _('Joining organization'),
                ngettext('You may not be part of more than {count} public organization.',
                         'You may not be part of more than {count} public organizations.',
                         max_orgs).format(count=max_orgs),
            )

        member_limit = org.get_member_limit()
        if member_limit is not None and org.members.count() >= member_limit:
            return generic_message(
                request,
                _('Joining organization'),
                _('This organization has reached its member limit (%(limit)d).') % {'limit': member_limit},
                status=403,
            )

        profile.organizations.add(org)
        profile.save()


class LeaveOrganization(OrganizationMembershipChange):
    def handle(self, request, org, profile):
        if not profile.organizations.filter(id=org.id).exists():
            return generic_message(request, _('Leaving organization'), _('You are not in "%s".') % org.short_name)
        if org.is_admin(profile):
            return generic_message(request, _('Leaving organization'), _('You cannot leave an organization you own.'))
        profile.organizations.remove(org)


class OrganizationRequestForm(Form):
    reason = forms.CharField(widget=forms.Textarea)


class RequestJoinOrganization(LoginRequiredMixin, SingleObjectMixin, FormView):
    model = Organization
    template_name = 'organization/requests/request.html'
    form_class = OrganizationRequestForm

    def dispatch(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object.requests.filter(user=self.request.profile, state='P').exists():
            return generic_message(self.request, _("Can't request to join %s") % self.object.name,
                                   _('You already have a pending request to join %s.') % self.object.name)
        return super(RequestJoinOrganization, self).dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super(RequestJoinOrganization, self).get_context_data(**kwargs)
        if self.object.is_open:
            raise Http404()
        context['title'] = _('Request to join %s') % self.object.name
        return context

    def form_valid(self, form):
        request = OrganizationRequest()
        request.organization = self.get_object()
        request.user = self.request.profile
        request.reason = form.cleaned_data['reason']
        request.state = 'P'
        request.save()
        return HttpResponseRedirect(reverse('request_organization_detail', args=(
            request.organization.slug, request.id,
        )))


class OrganizationRequestDetail(LoginRequiredMixin, TitleMixin, DetailView):
    model = OrganizationRequest
    template_name = 'organization/requests/detail.html'
    title = gettext_lazy('Join request detail')
    pk_url_kwarg = 'rpk'

    def get_object(self, queryset=None):
        object = super(OrganizationRequestDetail, self).get_object(queryset)
        profile = self.request.profile
        if object.user_id != profile.id and not object.organization.is_admin(profile):
            raise PermissionDenied()
        return object


OrganizationRequestFormSet = modelformset_factory(OrganizationRequest, extra=0, fields=('state',), can_delete=True)


class OrganizationRequestBaseView(LoginRequiredMixin, SingleObjectTemplateResponseMixin, SingleObjectMixin, View):
    model = Organization
    tab = None

    def get_object(self, queryset=None):
        organization = super(OrganizationRequestBaseView, self).get_object(queryset)
        if not organization.is_admin(self.request.profile):
            raise PermissionDenied()
        return organization

    def get_requests(self):
        queryset = self.object.requests.select_related('user__user').defer(
            'user__about', 'user__notes', 'user__user_script',
        ).order_by('-id')
        return queryset

    def get_context_data(self, **kwargs):
        context = super(OrganizationRequestBaseView, self).get_context_data(**kwargs)
        context['title'] = _('Managing join requests for %s') % self.object.name
        context['content_title'] = format_html(_('Managing join requests for %s') %
                                               ' <a href="{1}">{0}</a>', self.object.name,
                                               self.object.get_absolute_url())
        context['tab'] = self.tab
        return context


class OrganizationRequestView(OrganizationRequestBaseView):
    template_name = 'organization/requests/pending.html'
    tab = 'pending'

    def get_context_data(self, **kwargs):
        context = super(OrganizationRequestView, self).get_context_data(**kwargs)
        context['formset'] = self.formset
        return context

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        self.formset = OrganizationRequestFormSet(queryset=self.get_requests())
        context = self.get_context_data(object=self.object)
        return self.render_to_response(context)

    def get_requests(self):
        return super().get_requests().filter(state='P')

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        self.object = organization = self.get_object()
        organization = Organization.objects.select_for_update().get(pk=organization.pk)
        self.formset = formset = OrganizationRequestFormSet(request.POST, request.FILES, queryset=self.get_requests())
        if formset.is_valid():
            member_limit = organization.get_member_limit()
            if member_limit is not None:
                deleted_set = set(formset.deleted_forms)
                candidate_ids = {form.instance.user_id for form in formset.forms
                                 if form not in deleted_set and form.cleaned_data['state'] == 'A'}
                existing_ids = set(organization.members.filter(pk__in=candidate_ids).values_list('pk', flat=True))
                to_approve = len(candidate_ids - existing_ids)
                can_add = max(0, member_limit - organization.members.count())
                if to_approve > can_add:
                    msg1 = ngettext('Your organization can only receive %d more member.',
                                    'Your organization can only receive %d more members.', can_add) % can_add
                    msg2 = ngettext('You cannot approve %d user.',
                                    'You cannot approve %d users.', to_approve) % to_approve
                    messages.error(request, msg1 + '\n' + msg2)
                    return self.render_to_response(self.get_context_data(object=organization))

            approved, rejected = 0, 0
            for obj in formset.save():
                if obj.state == 'A':
                    obj.user.organizations.add(obj.organization)
                    approved += 1
                elif obj.state == 'R':
                    rejected += 1
            messages.success(request,
                             ngettext('Approved %d user.', 'Approved %d users.', approved) % approved + '\n' +
                             ngettext('Rejected %d user.', 'Rejected %d users.', rejected) % rejected)
            return HttpResponseRedirect(request.get_full_path())
        return self.render_to_response(self.get_context_data(object=organization))

    put = post


class OrganizationRequestLog(OrganizationRequestBaseView):
    states = ('A', 'R')
    tab = 'log'
    template_name = 'organization/requests/log.html'

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        context = self.get_context_data(object=self.object)
        return self.render_to_response(context)

    def get_context_data(self, **kwargs):
        context = super(OrganizationRequestLog, self).get_context_data(**kwargs)
        context['requests'] = self.get_requests().filter(state__in=self.states)
        return context


class CreateOrganization(PermissionRequiredMixin, TitleMixin, CreateView):
    template_name = 'organization/edit.html'
    model = Organization
    form_class = OrganizationForm
    permission_required = 'judge.add_organization'

    def get_title(self):
        if not self.request.user.is_superuser:
            return _('Create free organization')
        return _('Create new organization')

    def get_form_kwargs(self):
        kwargs = super(CreateOrganization, self).get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs

    def has_permission(self):
        if self.request.user.is_authenticated and not self.request.user.is_superuser:
            return True
        return super(CreateOrganization, self).has_permission()

    @staticmethod
    def get_org_admin_group():
        group, _ = Group.objects.get_or_create(name=settings.GROUP_PERMISSION_FOR_ORG_ADMIN)
        permission_codes = (
            'edit_organization_post',
            'create_private_contest',
            'create_organization_problem',
            'import_polygon_package',
        )
        permissions = Permission.objects.filter(content_type__app_label='judge', codename__in=permission_codes)
        if permissions:
            group.permissions.add(*permissions)
        return group

    @staticmethod
    def make_unique_organization_slug(name, exclude_pk=None):
        base = slugify(name or '')
        if not base:
            base = 'organization'
        if not base[0].isalpha():
            base = 'org-' + base

        candidate = base[:128]
        suffix = 2
        queryset = Organization.objects.all()
        if exclude_pk is not None:
            queryset = queryset.exclude(pk=exclude_pk)
        while queryset.filter(slug=candidate).exists():
            append = '-%d' % suffix
            candidate = '%s%s' % (base[:128 - len(append)], append)
            suffix += 1
        return candidate

    def form_valid(self, form):
        with revisions.create_revision(atomic=True):
            revisions.set_comment(_('Created on site'))
            revisions.set_user(self.request.user)

            org = form.save(commit=False)
            org.creator = self.request.profile
            if not self.request.user.is_superuser:
                org.paid_until = default_paid_until()
            org.save()
            form.save_m2m()
            if not self.request.user.is_superuser:
                org.admins.add(self.request.profile)
            self.object = org
            if not org.slug:
                org.slug = self.make_unique_organization_slug(org.name, exclude_pk=org.pk)
            # slug is show in url
            # short_name is show in ranking
            org.short_name = org.slug[:20]
            org.save()
            all_admins = org.admins.all()
            g = self.get_org_admin_group()
            for admin in all_admins:
                admin.user.groups.add(g)

            return HttpResponseRedirect(self.get_success_url())

    @staticmethod
    def format_cooldown_time(remaining):
        total_minutes = max(1, int(remaining.total_seconds() // 60))
        hours, minutes = divmod(total_minutes, 60)
        if hours and minutes:
            return _('%(hours)d hours %(minutes)d minutes') % {'hours': hours, 'minutes': minutes}
        if hours:
            return _('%(hours)d hours') % {'hours': hours}
        return _('%(minutes)d minutes') % {'minutes': minutes}

    def dispatch(self, request, *args, **kwargs):
        if self.has_permission():
            if not self.request.user.is_superuser:
                remaining, available_at = Organization.get_free_creation_remaining_cooldown(self.request.profile)
                if remaining > timezone.timedelta(0):
                    return generic_message(request, _("Can't create organization"),
                                           _('Please wait %(remaining)s before creating another free organization. '
                                             'You can create again at %(available_at)s.')
                                           % {
                                               'remaining': self.format_cooldown_time(remaining),
                                               'available_at': timezone.localtime(available_at).strftime(
                                                   '%Y-%m-%d %H:%M:%S',
                                               ),
                                           }, status=403)
            if self.request.user.profile.admin_of.count() >= settings.VNOJ_ORGANIZATION_ADMIN_LIMIT and \
               not self.request.user.has_perm('spam_organization'):
                return render(request, 'organization/create-limit-error.html', {
                    'admin_of': self.request.user.profile.admin_of.all(),
                    'admin_limit': settings.VNOJ_ORGANIZATION_ADMIN_LIMIT,
                    'title': _("Can't create organization"),
                }, status=403)
            return super(CreateOrganization, self).dispatch(request, *args, **kwargs)
        else:
            return generic_message(request, _("Can't create organization"),
                                   _('You are not allowed to create new organizations.'), status=403)


class EditOrganization(LoginRequiredMixin, TitleMixin, AdminOrganizationMixin, UpdateView):
    template_name = 'organization/edit.html'
    model = Organization
    form_class = OrganizationForm

    def get_title(self):
        return _('Editing %s') % self.object.name

    def get_form_kwargs(self):
        kwargs = super(EditOrganization, self).get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs

    def get_object(self, queryset=None):
        object = super(EditOrganization, self).get_object()
        if not self.can_edit_organization(object):
            raise PermissionDenied()
        return object

    def form_valid(self, form):
        with revisions.create_revision(atomic=True):
            revisions.set_comment(_('Edited from site'))
            revisions.set_user(self.request.user)
            return super(EditOrganization, self).form_valid(form)


class KickUserWidgetView(LoginRequiredMixin, AdminOrganizationMixin, SingleObjectMixin, View):
    def post(self, request, *args, **kwargs):
        organization = self.organization

        try:
            user = Profile.objects.get(id=request.POST.get('user', None))
        except Profile.DoesNotExist:
            return generic_message(request, _("Can't kick user"),
                                   _('The user you are trying to kick does not exist!'), status=400)

        if not organization.members.filter(id=user.id).exists():
            return generic_message(request, _("Can't kick user"),
                                   _('The user you are trying to kick is not in organization: %s') %
                                   organization.name, status=400)

        if organization.admins.filter(id=user.id).exists():
            return generic_message(request, _("Can't kick user"),
                                   _('The user you are trying to kick is an admin of organization: %s.') %
                                   organization.name, status=400)

        organization.members.remove(user)
        return HttpResponseRedirect(organization.get_users_url())


# using PublicOrganizationMixin to allow user to view org's public information
# like name, request join org, ...
# However, they cannot see the organization private blog
class OrganizationHome(TitleMixin, PublicOrganizationMixin, PostListBase):
    template_name = 'organization/home.html'

    def get_queryset(self):
        queryset = BlogPost.objects.filter(organization=self.organization)

        if not self.request.user.has_perm('judge.edit_all_post'):
            if not self.can_edit_organization():
                if self.request.profile in self.object:
                    # Normal user can only view public posts
                    queryset = queryset.filter(publish_on__lte=timezone.now(), visible=True)
                else:
                    # User cannot view organization blog
                    # if they are not in the org
                    # even if the org is public
                    return BlogPost.objects.none()
            else:
                # Org admin can view public posts & their own posts
                queryset = queryset.filter(Q(visible=True) | Q(authors=self.request.profile))

        if self.request.user.is_authenticated:
            profile = self.request.profile
            queryset = queryset.annotate(
                my_vote=FilteredRelation('votes', condition=Q(votes__voter_id=profile.id)),
            ).annotate(vote_score=Coalesce(F('my_vote__score'), Value(0)))

        return queryset.order_by('-sticky', '-publish_on').prefetch_related('authors__user')

    def get_context_data(self, **kwargs):
        context = super(OrganizationHome, self).get_context_data(**kwargs)
        context['first_page_href'] = reverse('organization_home', args=[self.object.slug])
        context['title'] = self.object.name
        context['can_edit'] = self.can_edit_organization()
        context['is_organization_admin'] = (
            self.request.user.is_authenticated and self.object.is_admin(self.request.profile)
        )
        context['is_member'] = self.request.profile in self.object
        context['can_view_storage'] = self.can_edit_organization()

        context['post_comment_counts'] = {
            int(page[2:]): count for page, count in
            Comment.objects
                   .filter(page__in=['b:%d' % post.id for post in context['posts']], hidden=False)
                   .values_list('page').annotate(count=Count('page')).order_by()
        }

        if not self.object.is_open:
            context['num_requests'] = OrganizationRequest.objects.filter(
                state='P',
                organization=self.object).count()

        user = self.request.user
        if context['is_member'] or \
           user.has_perm('judge.see_organization_problem') or \
           user.has_perm('judge.edit_all_problem'):
            context['new_problems'] = Problem.objects.filter(
                is_public=True, is_organization_private=True,
                organizations=self.object) \
                .order_by('-date', '-id')[:settings.DMOJ_BLOG_NEW_PROBLEM_COUNT]

        see_private_contest = user.has_perm('judge.see_private_contest') or user.has_perm('judge.edit_all_contest')
        if context['is_member'] or see_private_contest:
            new_contests = Contest.objects.filter(
                is_visible=True, is_organization_private=True,
                organizations=self.object) \
                .order_by('-end_time', '-id')

            if not see_private_contest:
                _filter = Q(is_private=False)
                if user.is_authenticated:
                    _filter |= Q(private_contestants=user.profile)
                new_contests = new_contests.filter(_filter)

            context['new_contests'] = new_contests[:settings.DMOJ_BLOG_NEW_PROBLEM_COUNT]

        return context


def _format_bytes(value):
    value = int(value or 0)
    units = ('B', 'KB', 'MB', 'GB', 'TB')
    size = float(value)
    unit = units[0]
    for unit in units:
        if size < 1024 or unit == units[-1]:
            break
        size /= 1024
    if unit == 'B':
        return '%d %s' % (value, unit)
    return '%.1f %s' % (size, unit)


class OrganizationStorage(AdminOrganizationMixin, ListView):
    template_name = 'organization/storage.html'
    context_object_name = 'usages'
    paginate_by = 50

    sort_map = {
        'size': '-allocated_bytes',
        'last_submission': '-problem__submission__date',
        'code': 'code',
    }

    def can_access_this_view(self):
        # Storage accounting is system-wide data; expose it to superusers only.
        return self.request.user.is_authenticated and self.request.user.is_superuser

    def get_queryset(self):
        queryset = StorageProblemUsage.objects.filter(owner_organization_id=self.organization.pk) \
            .select_related('problem') \
            .prefetch_related('problem__authors__user') \
            .annotate(last_submission=Max('problem__submission__date')) \
            .order_by('code')
        owner = self.request.GET.get('owner')
        if owner:
            queryset = queryset.filter(problem__authors__user__username=owner).distinct()
        local_status = self.request.GET.get('local_status')
        if local_status:
            queryset = queryset.filter(local_status=local_status)
        r2_status = self.request.GET.get('r2_status')
        if r2_status:
            if r2_status.lower() == 'none':
                queryset = queryset.filter(r2_status__iexact='none')
            else:
                queryset = queryset.filter(r2_status__iexact=r2_status)
        downloadable = self.request.GET.get('downloadable')
        if downloadable in ('0', '1'):
            queryset = queryset.filter(downloadable=downloadable == '1')
        age = self.request.GET.get('age')
        if age:
            now = timezone.now()
            if age == 'never':
                queryset = queryset.filter(last_submission__isnull=True)
            elif age == '0-7':
                queryset = queryset.filter(last_submission__gte=now - timezone.timedelta(days=7))
            elif age == '8-30':
                queryset = queryset.filter(
                    last_submission__lt=now - timezone.timedelta(days=7),
                    last_submission__gte=now - timezone.timedelta(days=30),
                )
            elif age == '31-90':
                queryset = queryset.filter(
                    last_submission__lt=now - timezone.timedelta(days=30),
                    last_submission__gte=now - timezone.timedelta(days=90),
                )
            elif age == '90+':
                queryset = queryset.filter(last_submission__lt=now - timezone.timedelta(days=90))
        sort = self.request.GET.get('sort')
        if sort in self.sort_map:
            queryset = queryset.order_by(self.sort_map[sort], 'code')
        return queryset

    def get_context_data(self, **kwargs):
        context = super(OrganizationStorage, self).get_context_data(**kwargs)
        org_storage_usage = getattr(self.organization, 'storage_usage', None)
        status, _status_created = StorageSystemStatus.objects.get_or_create(id=1)
        now = timezone.now()
        bucket_expr = Case(
            When(last_submission__isnull=True, then=Value('never')),
            When(last_submission__gte=now - timezone.timedelta(days=7), then=Value('0-7')),
            When(
                last_submission__lt=now - timezone.timedelta(days=7),
                last_submission__gte=now - timezone.timedelta(days=30),
                then=Value('8-30'),
            ),
            When(
                last_submission__lt=now - timezone.timedelta(days=30),
                last_submission__gte=now - timezone.timedelta(days=90),
                then=Value('31-90'),
            ),
            default=Value('90+'),
            output_field=CharField(),
        )
        bucket_rows = {
            row['age_bucket']: row
            for row in StorageProblemUsage.objects.filter(owner_organization_id=self.organization.pk)
            .annotate(last_submission=Max('problem__submission__date'))
            .annotate(age_bucket=bucket_expr)
            .values('age_bucket')
            .annotate(count=Count('pk'), bytes=Sum('allocated_bytes'))
        }
        buckets = []
        for key, label in (('0-7', _('0-7 days')), ('8-30', _('8-30 days')),
                           ('31-90', _('31-90 days')), ('90+', _('90+ days')), ('never', _('Never'))):
            row = bucket_rows.get(key, {})
            byte_count = row.get('bytes') or 0
            buckets.append({
                'key': key,
                'label': label,
                'count': row.get('count') or 0,
                'bytes': byte_count,
                'bytes_label': _format_bytes(byte_count),
            })
        max_bucket_bytes = max([bucket['bytes'] for bucket in buckets] or [0])
        for bucket in buckets:
            bucket['percent'] = int(bucket['bytes'] * 100 / max_bucket_bytes) if max_bucket_bytes else 0
        for problem_usage in context['usages']:
            authors = list(problem_usage.problem.authors.all())
            problem_usage.primary_author = authors[0] if authors else None
            problem_usage.r2_status_normalized = (problem_usage.r2_status or '').upper()
        quota = org_storage_usage.quota_bytes if org_storage_usage else 0
        used = org_storage_usage.total_allocated_bytes if org_storage_usage else 0
        problem_quota = org_storage_usage.problem_quota if org_storage_usage else 0
        problem_count = org_storage_usage.problem_count if org_storage_usage else 0
        context.update({
            'organization': self.organization,
            'title': _('Storage for %s') % self.organization.name,
            'content_title': _('Storage for %s') % self.organization.name,
            'storage_usage': org_storage_usage,
            'system_status': status,
            'quota_bytes': quota,
            'quota_used_bytes': used,
            'quota_used_label': _format_bytes(used),
            'quota_label': _format_bytes(quota) if quota else _('Unlimited'),
            'quota_percent': int(min(100, used * 100 / quota)) if quota else 0,
            'problem_quota': problem_quota,
            'problem_quota_label': problem_quota if problem_quota else _('Unlimited'),
            'problem_quota_used': problem_count,
            'problem_quota_percent': int(min(100, problem_count * 100 / problem_quota)) if problem_quota else 0,
            'age_buckets': buckets,
            'filters': self.request.GET,
            'format_bytes': _format_bytes,
        })
        return context


class ProblemListOrganization(PrivateOrganizationMixin, ProblemList):
    context_object_name = 'problems'
    template_name = 'organization/problem-list.html'
    permission_bypass = ['judge.see_organization_problem', 'judge.edit_all_problem']
    def get_hot_problems(self):
        return None

    def get_context_data(self, **kwargs):
        context = super(ProblemListOrganization, self).get_context_data(**kwargs)
        if not self.is_in_organization_subdomain():
            context['title'] = self.organization.name
        return context

    def get_filter(self):
        """Get filter for visible problems in an organization

        The logic of this is:
            - If user has perm `see_private_problem`, they
            can view all org's problem (including private problems)
            - Otherwise, they can view all public problems and
            problems that they are authors/curators/testers

        With that logic, Organization admins cannot view private
        problems of other admins unless they are authors/curators/testers
        """
        if self.request.user.has_perm('judge.see_private_problem'):
            return Q(organizations=self.organization)

        _filter = Q(is_public=True)

        # Authors, curators, and testers should always have access, so OR at the very end.
        if self.profile is not None:
            _filter |= Q(authors=self.profile)
            _filter |= Q(curators=self.profile)
            _filter |= Q(testers=self.profile)

        return _filter & Q(organizations=self.organization)


class ContestListOrganization(PrivateOrganizationMixin, ContestList):
    template_name = 'organization/contest-list.html'
    permission_bypass = ['judge.see_private_contest', 'judge.edit_all_contest']
    hide_private_contests = None

    def _get_queryset(self):
        query_set = super(ContestListOrganization, self)._get_queryset()
        query_set = query_set.filter(is_organization_private=True, organizations=self.organization)
        return query_set

    def get_context_data(self, **kwargs):
        context = super(ContestListOrganization, self).get_context_data(**kwargs)
        if not self.is_in_organization_subdomain():
            context['title'] = self.organization.name
        return context


class SubmissionListOrganization(InfinitePaginationMixin, PrivateOrganizationMixin, SubmissionsListBase):
    template_name = 'organization/submission-list.html'
    permission_bypass = ['judge.view_all_submission']

    @property
    def show_submission_stats(self):
        return not self.has_submission_filters

    def _get_queryset(self):
        query_set = super(SubmissionListOrganization, self)._get_queryset()
        query_set = query_set.filter(problem__organizations=self.organization)
        return query_set

    def _use_submission_window(self, queryset):
        return (not self.has_submission_filters and not getattr(self.request, 'offline_attempt', None)
                and connections[queryset.db].vendor == 'mysql')

    @cached_property
    def _visible_submission_problem_ids(self):
        return list(Problem.get_visible_problems(self.request.user).filter(organizations=self.organization)
                    .order_by().values_list('pk', flat=True))

    def get_queryset(self):
        queryset = super().get_queryset()
        if self._use_submission_window(queryset):
            # Narrow the index ranges while keeping the live permission checks in SQL.
            queryset = queryset.filter(problem_id__in=self._visible_submission_problem_ids)
        return queryset

    def get_infinite_page(self, queryset, page_number, page_size, paginator):
        fallback = super().get_infinite_page
        if (page_number < 1 or not self._use_submission_window(queryset)
                or not self._visible_submission_problem_ids):
            return fallback(queryset, page_number, page_size, paginator)

        offset = (page_number - 1) * page_size
        window_size = (self.pad_pages + 1) * page_size + 1
        candidates = queryset.values_list('pk', flat=True)[offset:offset + window_size]
        connection = connections[queryset.db]
        sql, params = candidates.query.get_compiler(using=queryset.db).as_sql()
        table = connection.ops.quote_name(queryset.model._meta.db_table)
        from_clause = f'FROM {table} '
        if from_clause not in sql:
            return fallback(queryset, page_number, page_size, paginator)
        # Reading these ranges beats scanning the global primary key for sparse organizations.
        sql = sql.replace(from_clause, from_clause + 'FORCE INDEX (judge_sub_problem_date_idx) ', 1)
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            ids = [row[0] for row in cursor.fetchall()]

        if not ids and page_number > 1:
            raise EmptyPage()
        page_ids = ids[:page_size]
        rows = list(queryset.filter(pk__in=page_ids))
        if [row.pk for row in rows] != page_ids:
            # A submission or its visibility changed while the page was being loaded.
            self.__dict__.pop('_visible_submission_problem_ids', None)
            return fallback(super().get_queryset(), page_number, page_size, paginator)
        return InfinitePage(rows, page_number, queryset, page_size, self.pad_pages, paginator,
                            lookahead_count=max(0, len(ids) - page_size))

    def get_context_data(self, **kwargs):
        context = super(SubmissionListOrganization, self).get_context_data(**kwargs)
        if not self.is_in_organization_subdomain():
            context['title'] = self.organization.name
            context['content_title'] = self.organization.name
        return context


class ProblemCreateOrganization(PaidOrganizationFeatureMixin, ProblemCreate):
    permission_required = 'judge.create_organization_problem'

    def get_initial(self):
        initial = super(ProblemCreateOrganization, self).get_initial()
        initial = initial.copy()
        initial['code'] = get_organization_code_prefix(self.organization.slug)
        return initial

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['org_pk'] = self.organization.pk
        return kwargs

    def form_valid(self, form):
        with revisions.create_revision(atomic=True):
            self.object = problem = form.save()
            problem.authors.add(self.request.user.profile)
            problem.allowed_languages.set(Language.objects.filter(include_in_problem=True))

            problem.is_organization_private = True
            problem.storage_owner_organization = self.organization
            problem.organizations.add(self.organization)
            problem.date = timezone.now()
            self.save_statement(form, problem)
            problem.save()

            revisions.set_comment(_('Created on site'))
            revisions.set_user(self.request.user)

        on_new_problem.delay(problem.code)
        return HttpResponseRedirect(self.get_success_url())


class ProblemImportPolygonOrganization(PaidOrganizationFeatureMixin, ProblemImportPolygon):
    template_name = 'organization/import-polygon.html'
    permission_required = 'judge.import_polygon_package'

    def has_permission(self):
        # Organization admins should be able to import only in organization scope.
        return self.request.user.has_perm('judge.import_polygon_package')

    def get_initial(self):
        initial = super(ProblemImportPolygonOrganization, self).get_initial()
        initial = initial.copy()
        initial['code'] = get_organization_code_prefix(self.organization.slug)
        return initial

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['org_pk'] = self.organization.pk
        kwargs['user'] = self.request.user
        return kwargs

    def post(self, request, *args, **kwargs):
        form = self.get_form()
        formset = self.get_formset()
        if form.is_valid() and formset.is_valid():
            translation_language_map = {}
            main_statement_language = None

            if len(formset) > 1:
                for statement in formset:
                    polygon_language = statement.cleaned_data['polygon_language']
                    site_language = statement.cleaned_data['site_language']

                    if site_language == settings.LANGUAGE_CODE:
                        main_statement_language = polygon_language
                    else:
                        translation_language_map[polygon_language] = site_language

            try:
                with revisions.create_revision(atomic=True):
                    problem = import_polygon_package(
                        form.cleaned_data['package'],
                        problem_code=form.cleaned_data['code'],
                        authors=[self.request.user.profile],
                        organization=self.organization,
                        interactive=False,
                        ignore_zero_point_batches=form.cleaned_data['ignore_zero_point_batches'],
                        ignore_zero_point_cases=form.cleaned_data['ignore_zero_point_cases'],
                        allow_missing_statement=False,
                        main_statement_language=main_statement_language,
                        main_tutorial_language=form.cleaned_data.get('main_tutorial_language') or None,
                        translation_language_map=translation_language_map,
                        do_update=form.cleaned_data.get('do_update', False),
                        append_main_solution_to_tutorial=form.cleaned_data.get('append_main_solution_to_tutorial', False),
                        override_statements=form.cleaned_data.get('override_statements', True),
                    )
                    if not problem.is_organization_private:
                        problem.is_organization_private = True
                        problem.save(update_fields=['is_organization_private'])
                    if not problem.organizations.filter(pk=self.organization.pk).exists():
                        problem.organizations.add(self.organization)
                    if problem.storage_owner_organization_id is None:
                        problem.storage_owner_organization = self.organization
                        problem.save(update_fields=['storage_owner_organization'])
                    self._apply_exam_tag_metadata(problem, form)
                    revisions.set_comment(_('Imported from Polygon package'))
                    revisions.set_user(self.request.user)
            except CommandError as e:
                form.add_error(None, str(e))
                return self.form_invalid(form)

            on_new_problem.delay(problem.code)
            return HttpResponseRedirect(reverse('problem_detail', args=[problem.code]))

        return self.render_to_response(self.get_context_data())


class BlogPostCreateOrganization(AdminOrganizationMixin, PermissionRequiredMixin, BlogPostCreate):
    permission_required = 'judge.edit_organization_post'

    def get_initial(self):
        initial = super(BlogPostCreateOrganization, self).get_initial()
        initial = initial.copy()
        initial['publish_on'] = timezone.now()
        return initial

    def form_valid(self, form):
        with revisions.create_revision(atomic=True):
            post = form.save()
            post.authors.add(self.request.user.profile)
            post.slug = ''.join(x for x in self.organization.slug.lower() if x.isalpha())  # Initial post slug
            post.organization = self.organization
            post.save()

            revisions.set_comment(_('Created on site'))
            revisions.set_user(self.request.user)

        return HttpResponseRedirect(post.get_absolute_url())


class ContestCreateOrganization(AdminOrganizationMixin, CreateContest):
    permission_required = 'judge.create_private_contest'

    def get_initial(self):
        initial = super(ContestCreateOrganization, self).get_initial()
        initial = initial.copy()
        initial['key'] = get_organization_code_prefix(self.organization.slug)
        return initial

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['org_pk'] = self.organization.pk
        return kwargs

    def get_contest_problem_org_pk(self):
        return self.organization.pk

    def save_contest_form(self, form):
        self.object = form.save()
        self.object.authors.add(self.request.profile)
        self.object.is_organization_private = True
        self.object.organizations.add(self.organization)
        self.object.save()
