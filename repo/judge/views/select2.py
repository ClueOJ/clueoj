from sys import maxsize

from django.core.exceptions import ImproperlyConfigured
from django.db.models import F, Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils.encoding import smart_str
from django.views.generic.list import BaseListView

from judge.jinja2.gravatar import gravatar
from judge.models import Comment, Contest, ExamTag, Organization, Problem, Profile, Tag, TagGroup
from judge.utils.problem_mirror import get_mirrorable_source_queryset


def _get_user_queryset(term):
    qs = Profile.objects
    if term.endswith(' '):
        qs = qs.filter(user__username=term.strip())
    else:
        qs = qs.filter(user__username__icontains=term)
    return qs


def _get_organization_user_queryset(org_pk, term):
    qs = get_object_or_404(Organization, pk=org_pk).members
    qs = qs.filter(Q(user__username__icontains=term.strip()) | Q(user__first_name__icontains=term.strip()))
    return qs


class Select2View(BaseListView):
    paginate_by = 20

    def get(self, request, *args, **kwargs):
        self.request = request
        self.term = kwargs.get('term', request.GET.get('term', ''))
        self.object_list = self.get_queryset()
        context = self.get_context_data()

        return JsonResponse({
            'results': [
                {
                    'text': smart_str(self.get_name(obj)),
                    'id': obj.pk,
                } for obj in context['object_list']],
            'more': context['page_obj'].has_next(),
        })

    def get_name(self, obj):
        return str(obj)


class UserSelect2View(Select2View):
    def get(self, request, *args, **kwargs):
        if 'multiple_terms[]' not in request.GET:
            return super().get(request, args, kwargs)

        terms = request.GET.getlist('multiple_terms[]')
        qs = Profile.objects.filter(user__username__in=terms).annotate(username=F('user__username')).only('id')

        return JsonResponse({
            'results': [
                {
                    'text': smart_str(self.get_name(obj)),
                    'id': obj.pk,
                } for obj in qs],
        })

    def get_queryset(self):
        return _get_user_queryset(self.term).annotate(username=F('user__username')).only('id')

    def get_name(self, obj):
        return obj.username


class OrganizationUserSelect2View(Select2View):
    def get(self, request, *args, **kwargs):
        if 'multiple_terms[]' not in request.GET:
            return super().get(request, args, kwargs)

        terms = request.GET.getlist('multiple_terms[]')
        qs = get_object_or_404(Organization, pk=self.org_pk).members \
            .filter(user__username__in=terms) \
            .annotate(username=F('user__username'), name=F('user__first_name')) \
            .only('id')

        return JsonResponse({
            'results': [
                {
                    'text': smart_str(self.get_name(obj)),
                    'id': obj.pk,
                } for obj in qs],
        })

    def dispatch(self, request, *args, **kwargs):
        if 'pk' not in kwargs:
            raise ImproperlyConfigured('Must pass a pk')
        self.org_pk = kwargs['pk']
        return super(OrganizationUserSelect2View, self).dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return _get_organization_user_queryset(self.org_pk, self.term).annotate(
            username=F('user__username'),
            name=F('user__first_name'),
        ).only('id')

    def get_name(self, obj):
        return obj.username + (f' | {obj.name}' if obj.name else '')


class TagGroupSelect2View(Select2View):
    def get_queryset(self):
        return TagGroup.objects.filter(code__icontains=self.term, name__icontains=self.term)


class TagSelect2View(Select2View):
    def get_queryset(self):
        return Tag.objects.filter(code__icontains=self.term, name__icontains=self.term,
                                  group__code__icontains=self.term, group__name__icontains=self.term)


class ExamTagSelect2View(Select2View):
    def get_queryset(self):
        if not self.request.user.is_authenticated or not self.request.user.is_superuser:
            return ExamTag.objects.none()

        return ExamTag.objects.filter(
            Q(slug__icontains=self.term) |
            Q(name__icontains=self.term) |
            Q(exam_type__icontains=self.term) |
            Q(province__icontains=self.term) |
            Q(category__name__icontains=self.term),
        ).select_related('category').order_by('sort_order', 'name', 'slug')

    def get_name(self, obj):
        suffix = []
        if obj.year:
            suffix.append(str(obj.year))
        if obj.category_id:
            suffix.append(obj.category.name)
        if obj.exam_type:
            suffix.append(obj.exam_type)
        if obj.province:
            suffix.append(obj.province)
        suffix_text = ' - '.join(suffix)
        if suffix_text:
            return f'{obj.name} ({suffix_text})'
        return obj.name


class OrganizationSelect2View(Select2View):
    def get_queryset(self):
        return Organization.objects.filter(name__icontains=self.term)


class ProblemSelect2View(Select2View):
    def get_queryset(self):
        org_pk = self.request.GET.get('org_pk')
        if org_pk:
            organization = get_object_or_404(Organization, pk=org_pk)
            if organization.is_free_plan:
                return Problem.get_public_problems() \
                    .filter(Q(code__icontains=self.term) | Q(name__icontains=self.term))

        return Problem.get_visible_problems(self.request.user) \
            .filter(Q(code__icontains=self.term) | Q(name__icontains=self.term))


class MirrorProblemSelect2View(Select2View):
    def get(self, request, *args, **kwargs):
        self.term = kwargs.get('term', request.GET.get('term', ''))
        page = request.GET.get('page') or '1'
        if page == 'last':
            return super().get(request, *args, **kwargs)
        try:
            page = int(page)
        except ValueError as exc:
            raise Http404() from exc
        if not 1 <= page <= maxsize // self.paginate_by:
            raise Http404()

        start = (page - 1) * self.paginate_by
        matches = list(self.get_queryset()[start:start + self.paginate_by + 1])
        if page > 1 and not matches:
            raise Http404()
        return JsonResponse({
            'results': [{'id': obj.pk, 'text': self.get_name(obj)} for obj in matches[:self.paginate_by]],
            'more': len(matches) > self.paginate_by,
        })

    def get_name(self, obj):
        return '%s - %s' % (obj.code, obj.name)

    def get_queryset(self):
        target_problem = None
        target_problem_id = self.request.GET.get('target')
        if target_problem_id and target_problem_id.isdigit():
            target_problem = Problem.objects.only('pk').filter(pk=int(target_problem_id)).first()

        return get_mirrorable_source_queryset(
            self.request.user,
            target_problem=target_problem,
        ).filter(Q(code__icontains=self.term) | Q(name__icontains=self.term)).only('code', 'name').order_by('code')


class ContestSelect2View(Select2View):
    def get_queryset(self):
        return Contest.get_visible_contests(self.request.user) \
                      .filter(Q(key__icontains=self.term) | Q(name__icontains=self.term))


class CommentSelect2View(Select2View):
    def get_queryset(self):
        return Comment.objects.filter(page__icontains=self.term)


class UserSearchSelect2View(BaseListView):
    paginate_by = 20

    def get_queryset(self):
        return _get_user_queryset(self.term).filter(is_unlisted=False)

    def get(self, request, *args, **kwargs):
        self.request = request
        self.kwargs = kwargs
        self.term = kwargs.get('term', request.GET.get('term', ''))
        self.gravatar_size = request.GET.get('gravatar_size', 128)
        self.gravatar_default = request.GET.get('gravatar_default', None)

        self.object_list = self.get_queryset().values_list('pk', 'user__username', 'user__email', 'display_rank',
                                                           'username_display_override')

        context = self.get_context_data()

        return JsonResponse({
            'results': [
                {
                    'text': username_override or username,
                    'id': username,
                    'gravatar_url': gravatar(email, self.gravatar_size, self.gravatar_default),
                    'display_rank': display_rank,
                } for pk, username, email, display_rank, username_override in context['object_list']],
            'more': context['page_obj'].has_next(),
        })

    def get_name(self, obj):
        return str(obj)


class ContestUserSearchSelect2View(UserSearchSelect2View):
    def get_queryset(self):
        contest = get_object_or_404(Contest, key=self.kwargs['contest'])
        if not contest.is_accessible_by(self.request.user) or not contest.can_see_full_scoreboard(self.request.user):
            raise Http404()

        return Profile.objects.filter(contest_history__contest=contest,
                                      user__username__icontains=self.term).distinct()


class TicketUserSelect2View(UserSearchSelect2View):
    def get_queryset(self):
        return Profile.objects.filter(tickets__isnull=False,
                                      user__username__icontains=self.term).distinct()


class AssigneeSelect2View(UserSearchSelect2View):
    def get_queryset(self):
        return Profile.objects.filter(assigned_tickets__isnull=False,
                                      user__username__icontains=self.term).distinct()
