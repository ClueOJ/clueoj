from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import BigIntegerField, Case, Count, F, IntegerField, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Coalesce
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from django.views.generic import TemplateView

from judge.models import Organization, Problem, ProblemTestCase
from judge.utils.problem_organization import problem_organization
from judge.utils.views import TitleMixin


class TestDataUsage(LoginRequiredMixin, TitleMixin, TemplateView):
    template_name = 'status/test-data-usage.html'
    title = _('Test data by organization')

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_superuser:
            if 'slug' in kwargs:
                raise PermissionDenied()
            raise Http404()
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        test_counts = ProblemTestCase.objects.filter(
            dataset_id=OuterRef('test_data_root_id'), type='C',
        ).order_by().values('dataset_id').annotate(total=Count('pk')).values('total')
        problems = Problem.objects.annotate(
            reporting_organization_id=problem_organization(),
            test_data_root_id=Coalesce('mirror_of_id', 'pk', output_field=IntegerField()),
            applied_root_size_bytes=Case(
                When(mirror_of_id__isnull=False, then=F('mirror_of__test_data_usage__size_bytes')),
                default=F('test_data_usage__size_bytes'), output_field=BigIntegerField(),
            ),
            external_test_data=Case(
                When(external_problem__is_active=True, then=Value(True)),
                default=Value(False),
            ),
            reported_test_count=Case(
                When(external_problem__is_active=True, then=Value(None)),
                When(applied_root_size_bytes=0, then=Value(0)),
                default=Subquery(test_counts, output_field=IntegerField()),
            ),
            reported_size_bytes=Case(
                When(Q(mirror_of_id__isnull=False) | Q(external_problem__is_active=True), then=Value(0)),
                default=F('test_data_usage__size_bytes'), output_field=BigIntegerField(),
            ),
        )
        slug = self.kwargs.get('slug')
        unassigned = self.request.GET.get('organization') == 'unassigned'
        if slug is None and not unassigned:
            context['organizations'] = self.organization_totals(problems)
            return context

        organization = get_object_or_404(Organization, slug=slug) if slug is not None else None
        problems = problems.filter(reporting_organization_id=organization.pk if organization else None)
        problems = problems.select_related('mirror_of').only(
            'code', 'is_locked', 'mirror_of__code', 'mirror_of__is_locked',
        ).order_by('code')
        page = Paginator(problems, 50).get_page(self.request.GET.get('page'))
        context.update(organization=organization, detail=True, page=page)
        if organization:
            context['content_title'] = _('%(organization)s test data') % {'organization': organization.name}
        else:
            context['content_title'] = _('Test data without an organization')
        return context

    def organization_totals(self, problems):
        rows = {}
        seen = set()
        for problem in problems.order_by().values(
            'pk', 'reporting_organization_id', 'mirror_of_id', 'external_test_data',
            'reported_test_count', 'reported_size_bytes',
        ).iterator(chunk_size=1000):
            organization_id = problem['reporting_organization_id']
            row = rows.setdefault(organization_id, {
                'organization': None, 'problems': 0, 'tests': 0, 'size': 0, 'missing': 0,
            })
            row['problems'] += 1
            row['size'] += problem['reported_size_bytes'] or 0
            if problem['reported_size_bytes'] is None:
                row['missing'] += 1
            dataset = (organization_id, problem['mirror_of_id'] or problem['pk'])
            if problem['external_test_data'] or dataset in seen:
                continue
            seen.add(dataset)
            row['tests'] += problem['reported_test_count'] or 0
        for org in Organization.objects.filter(pk__in=[pk for pk in rows if pk is not None]):
            rows[org.pk]['organization'] = org
        return sorted(rows.values(), key=lambda row: -row['size'])
