from collections import defaultdict
from datetime import date
from urllib.parse import urlencode

from django.core.cache import cache
from django.http import Http404, JsonResponse, QueryDict
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic import TemplateView

from judge.models import ExamCategory, ExamHostLocation, ExamProvince, ExamTag, ExamUserProgress, Problem, \
    SiteContentSettings, Submission
from judge.tasks import rebuild_exams_snapshots
from judge.utils.batch_scoring import scaled_score
from judge.utils.celery import task_status_url_by_id
from judge.utils.diggpaginator import DiggPaginator, InvalidPage
from judge.utils.exams import load_current_exam_snapshot
from judge.utils.score_milestones import evaluate_score_milestones
from judge.utils.views import TitleMixin, paginate_query_context


STATUS_LABELS = {
    'complete': _('Đã có'),
    'updating': _('Đang cập nhật'),
    'missing': _('Không sở hữu'),
}
EXAM_LIST_FILTER_PARAMS = frozenset({
    'keyword', 'exam_category', 'exam_type', 'province', 'host_location', 'year',
    'hide_completed', 'compare_milestones', 'date_sort', 'year_sort',
})
EXAM_LIST_QUERY_PARAMS = EXAM_LIST_FILTER_PARAMS | {'view', 'page'}


def _exam_list_url(params=None):
    path = reverse('exams_list')
    return f'{path}?{urlencode(params)}' if params else path


def _format_points(value):
    text = f'{float(value or 0):.3f}'.rstrip('0').rstrip('.')
    return text or '0'


def _normalize_percent(value):
    return max(0.0, min(100.0, round(float(value or 0), 1)))


def _parse_exam_date(raw_value):
    if not raw_value:
        return None
    if isinstance(raw_value, date):
        return raw_value
    if isinstance(raw_value, str):
        try:
            return date.fromisoformat(raw_value.strip())
        except ValueError:
            return None
    return None


def _format_exam_date(raw_value):
    parsed = _parse_exam_date(raw_value)
    if parsed is None:
        return '-'
    return parsed.strftime('%d/%m/%Y')


def _compute_progress_points(case_points, case_total, exam_problem_points, is_partial):
    return min(scaled_score(case_points, case_total, exam_problem_points, is_partial), exam_problem_points)


def _normalize_payload():
    payload = load_current_exam_snapshot()

    for item in payload.get('items', []):
        item['status_label'] = str(STATUS_LABELS.get(item['status'], item['status']))
    return payload


def _load_detail_payload(slug):
    return load_current_exam_snapshot(slug)


class ExamsListView(TitleMixin, TemplateView):
    template_name = 'exams/list.html'
    title = _('Exam library')
    paginate_by = 25

    def _compare_milestones_selected(self):
        return self.request.GET.get('compare_milestones', '0').strip().lower() in {'1', 'true', 'on', 'yes'}

    def _hide_completed_selected(self):
        return self.request.GET.get('hide_completed', '').strip().lower() in {'1', 'true', 'on', 'yes'}

    def _selected_category(self):
        return (
            self.request.GET.get('exam_category', '').strip() or
            self.request.GET.get('exam_type', '').strip()  # Legacy query param compatibility.
        )

    def _category_cards(self, items, selected_category):
        items_by_category = defaultdict(list)
        for item in items:
            items_by_category[(item.get('category') or '').lower()].append(item)

        categories = (
            ExamCategory.objects
            .filter(is_active=True)
            .order_by('sort_order', 'name')
            .values_list('name', flat=True)
        )
        cards = []
        for name in categories:
            category_items = items_by_category.get(name.lower())
            if not category_items:
                continue
            years = [item['year'] for item in category_items if item.get('year') is not None]
            cards.append({
                'name': name,
                'href': _exam_list_url({'exam_category': name}),
                'selected': name.lower() == selected_category.lower(),
                'count': len(category_items),
                'first_year': min(years) if years else None,
                'last_year': max(years) if years else None,
            })
        return cards

    def _province_choices(self, items, selected_value):
        provinces = list(
            ExamProvince.objects
            .filter(is_active=True)
            .order_by('sort_order', 'name')
            .values_list('name', flat=True)
        )
        if selected_value and selected_value not in provinces:
            provinces.append(selected_value)
        return [('', str(_('Tất cả')))] + [(value, value) for value in provinces]

    def _selected_year(self):
        return self.request.GET.get('year', '').strip()

    def _host_location_choices(self, selected_value):
        locations = list(
            ExamHostLocation.objects
            .filter(is_active=True)
            .order_by('sort_order', 'name')
            .values_list('name', flat=True)
        )
        if selected_value and selected_value not in locations:
            locations.append(selected_value)
        return [('', str(_('Tất cả')))] + [(value, value) for value in locations]

    def _year_choices(self, items, selected_value):
        years = sorted({int(item['year']) for item in items if item.get('year') is not None}, reverse=True)
        choices = [('', str(_('Tất cả')))] + [(str(year), str(year)) for year in years]
        if selected_value and selected_value not in {value for value, _ in choices}:
            choices.append((selected_value, selected_value))
        return choices

    def _filter_items(self, items):
        keyword = self.request.GET.get('keyword', '').strip().lower()
        category = self._selected_category().lower()
        province = self.request.GET.get('province', '').strip()
        host_location = self.request.GET.get('host_location', '').strip()
        year = self._selected_year()

        def matched(item):
            if keyword:
                haystack = ' '.join([
                    item.get('name', ''),
                    item.get('category', ''),
                    item.get('province', ''),
                    item.get('exam_type', ''),
                    item.get('status_note', ''),
                ]).lower()
                if keyword not in haystack:
                    return False
            if category and category != (item.get('category', '') or '').lower():
                return False
            if province and province != (item.get('province', '') or ''):
                return False
            if host_location and host_location != (item.get('host_location', '') or ''):
                return False
            if year and str(item.get('year') or '') != year:
                return False
            return True

        return [item for item in items if matched(item)]

    def _decorate_item(self, item, selected_category):
        exam_kind = item.get('category') or item.get('exam_type') or ''
        meta_parts = []
        if item.get('year'):
            meta_parts.append(str(item['year']))
        if exam_kind and not selected_category:
            meta_parts.append(exam_kind)
        if item.get('province'):
            meta_parts.append('%s: %s' % (_('Participant scope'), item['province']))
        item['exam_kind'] = exam_kind
        item['meta_line'] = ' · '.join(meta_parts)
        item['exam_date_display'] = _format_exam_date(item.get('exam_date'))

    def _sort_items(self, items):
        def _date_sort_key(item):
            parsed_date = _parse_exam_date(item.get('exam_date'))
            if parsed_date is None:
                return 1, 0, item.get('name', '')
            return 0, -parsed_date.toordinal(), item.get('name', '')

        return sorted(
            items,
            key=_date_sort_key,
        )

    def _progress_by_exam(self, items):
        if not self.request.user.is_authenticated:
            return {}

        exam_ids = [item['id'] for item in items if item.get('id')]
        if not exam_ids:
            return {}

        progress_rows = ExamUserProgress.objects.filter(
            user_id=self.request.user.profile.id,
            exam_tag_id__in=exam_ids,
        )
        return {row.exam_tag_id: row for row in progress_rows}

    def _is_completed_progress(self, progress):
        if progress is None:
            return False
        if _normalize_percent(progress.percent) >= 100:
            return True
        total_points = float(progress.total_points or 0)
        if total_points <= 0:
            return False
        return float(progress.earned_points or 0) >= total_points

    def _build_user_progress(self, item, progress):
        if not self.request.user.is_authenticated:
            return None

        total_points = float(item.get('total_points') or 0)
        if progress is not None:
            earned_points = float(progress.earned_points or 0)
            total_for_display = float(progress.total_points or total_points)
            if total_for_display <= 0:
                total_for_display = total_points
            percent = _normalize_percent(progress.percent)
        else:
            earned_points = 0.0
            total_for_display = total_points
            percent = 0.0

        if total_for_display > 0:
            text = f'{_format_points(earned_points)}/{_format_points(total_for_display)} · {percent:.1f}%'
        else:
            text = f'{_format_points(earned_points)} · 0.0%'

        return {
            'earned_points': earned_points,
            'total_points': total_for_display,
            'percent': percent,
            'percent_css': f'{percent:.1f}',
            'text': text,
        }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        payload = _normalize_payload()
        items = payload.get('items', [])
        query = self.request.GET
        selected_category = self._selected_category()
        has_legacy_filters = bool(EXAM_LIST_FILTER_PARAMS.intersection(query))
        show_results = query.get('view') == 'list' or has_legacy_filters or 'page' in query
        all_exams_url = _exam_list_url({'view': 'list'})
        context.update({
            'category_cards': self._category_cards(items, selected_category),
            'show_results': show_results,
            'all_exams_url': all_exams_url,
            'exam_contribution_url': SiteContentSettings.objects.values_list(
                'exam_contribution_url', flat=True,
            ).first(),
        })
        if not show_results:
            return context

        hide_completed = self._hide_completed_selected()
        compare_milestones = self._compare_milestones_selected()
        filtered_items = [dict(item) for item in self._sort_items(self._filter_items(items))]
        progress_by_exam = self._progress_by_exam(filtered_items)
        if hide_completed:
            filtered_items = [
                item for item in filtered_items
                if not self._is_completed_progress(progress_by_exam.get(item.get('id')))
            ]

        paginator = DiggPaginator(filtered_items, self.paginate_by, body=6, padding=2)
        page_number = query.get('page', 1)
        try:
            page_obj = paginator.page(page_number, softlimit=True)
        except InvalidPage:
            page_obj = paginator.page(1, softlimit=True)

        page_items = list(page_obj.object_list)
        for item in page_items:
            self._decorate_item(item, selected_category)
            progress = progress_by_exam.get(item.get('id'))
            item['user_progress'] = self._build_user_progress(item, progress)
            item['score_reference_view'] = evaluate_score_milestones(
                item.get('score_reference'), progress.earned_points if progress else 0,
                self.request.user.is_authenticated and compare_milestones,
            )

        context['summary'] = payload.get('summary', {})
        context['items'] = page_items
        context['page_obj'] = page_obj
        context['paginator'] = paginator
        context['total_pages'] = paginator.num_pages
        context['current_page'] = page_obj.number
        context['result_count'] = paginator.count
        context['reset_filters_url'] = (
            _exam_list_url({'exam_category': selected_category}) if selected_category else all_exams_url
        )
        list_query = {key: value for key, value in query.items() if key in EXAM_LIST_QUERY_PARAMS}
        context['exam_detail_query'] = '?' + urlencode({'from_list': urlencode(list_query)})
        selected_province = query.get('province', '').strip()
        selected_host_location = query.get('host_location', '').strip()
        selected_year = self._selected_year()
        context['province_choices'] = self._province_choices(items, selected_province)
        context['host_location_choices'] = self._host_location_choices(selected_host_location)
        context['year_choices'] = self._year_choices(items, selected_year)
        context['filters'] = {
            'keyword': query.get('keyword', '').strip(),
            'exam_category': selected_category,
            'province': selected_province,
            'host_location': selected_host_location,
            'year': selected_year,
            'hide_completed': hide_completed,
            'compare_milestones': compare_milestones,
        }
        context['generated_at'] = payload.get('generated_at')
        context.update(paginate_query_context(self.request))
        if not has_legacy_filters and query.get('view') != 'list':
            context['first_page_href'] = all_exams_url  # A legacy ?page=2 must return to results.
        return context


class ExamDetailView(TitleMixin, TemplateView):
    template_name = 'exams/detail.html'

    def _hydrate_problem_progress(self, data):
        problems = data.get('problems') or []
        if not self.request.user.is_authenticated:
            for problem in problems:
                problem['user_progress'] = None
            return

        problem_codes = [problem.get('code') for problem in problems if problem.get('code')]
        if not problem_codes:
            return

        problem_rows = list(
            Problem.objects
            .filter(code__in=problem_codes)
            .values_list('id', 'code', 'partial'),
        )
        meta_by_code = {
            code: {
                'id': problem_id,
                'partial': bool(is_partial),
            }
            for problem_id, code, is_partial in problem_rows
        }
        config_by_problem_id = {}
        for problem in problems:
            meta = meta_by_code.get(problem.get('code'))
            if not meta:
                continue
            config_by_problem_id[meta['id']] = {
                'points': float(problem.get('exam_points') or 0),
                'partial': meta['partial'],
            }

        best_points_by_problem = {}
        if config_by_problem_id:
            submissions = (
                Submission.visible
                .filter(
                    user_id=self.request.user.profile.id,
                    problem_id__in=config_by_problem_id.keys(),
                    status='D',
                )
                .only('problem_id', 'case_points', 'case_total')
            )
            for submission in submissions.iterator():
                config = config_by_problem_id.get(submission.problem_id)
                if config is None:
                    continue
                submission_points = _compute_progress_points(
                    case_points=submission.case_points,
                    case_total=submission.case_total,
                    exam_problem_points=config['points'],
                    is_partial=config['partial'],
                )
                previous_points = best_points_by_problem.get(submission.problem_id, 0)
                if submission_points > previous_points:
                    best_points_by_problem[submission.problem_id] = submission_points

        for problem in problems:
            exam_points = float(problem.get('exam_points') or 0)
            meta = meta_by_code.get(problem.get('code'))
            earned_points = float(best_points_by_problem.get(meta['id'], 0)) if meta else 0.0
            if exam_points > 0:
                percent = _normalize_percent(round(earned_points / exam_points * 100, 1))
                text = f'{_format_points(earned_points)}/{_format_points(exam_points)} · {percent:.1f}%'
            else:
                percent = 0.0
                text = f'{_format_points(earned_points)} · 0.0%'
            problem['user_progress'] = {
                'earned_points': earned_points,
                'total_points': exam_points,
                'percent': percent,
                'percent_css': f'{percent:.1f}',
                'text': text,
            }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        slug = self.kwargs['slug']
        data = _load_detail_payload(slug)
        if data is None:
            raise Http404()
        progress = None
        if self.request.user.is_authenticated and data.get('score_reference'):
            progress = ExamUserProgress.objects.filter(
                user_id=self.request.user.profile.id, exam_tag_id=data['id'],
            ).first()
        data['score_reference_view'] = evaluate_score_milestones(
            data.get('score_reference'), progress.earned_points if progress else 0,
            self.request.user.is_authenticated,
        )
        self._hydrate_problem_progress(data)
        data['status_label'] = str(STATUS_LABELS.get(data['status'], data['status']))
        data['exam_date_display'] = _format_exam_date(data.get('exam_date'))
        can_manage_exams = self.request.user.is_authenticated and self.request.user.is_superuser
        if can_manage_exams and not data.get('id'):
            data['id'] = ExamTag.objects.filter(slug=slug).values_list('id', flat=True).first()
        context['offline_exam'] = ExamTag.objects.filter(slug=slug, is_public=True).first()
        if context['offline_exam']:
            day_map = dict(context['offline_exam'].problem_points.values_list('problem__code', 'day_number'))
            for problem in data.get('problems', []):
                problem['day_number'] = day_map.get(problem['code'], 1)
        context['exam'] = data
        context['title'] = data['name']
        from_list = QueryDict(self.request.GET.get('from_list', ''))
        list_params = {key: value for key, value in from_list.items() if key in EXAM_LIST_QUERY_PARAMS}
        if not list_params and data.get('category'):
            list_params['exam_category'] = data['category']
        context['exam_list_url'] = _exam_list_url(list_params)
        context['can_manage_exams'] = can_manage_exams
        context['exam_admin_change_url'] = (
            reverse('admin:judge_examtag_change', args=[data['id']])
            if can_manage_exams and data.get('id') else ''
        )
        return context


class ExamsListApiView(View):
    def get(self, request, *args, **kwargs):
        return JsonResponse(_normalize_payload())


class ExamDetailApiView(View):
    def get(self, request, slug, *args, **kwargs):
        data = _load_detail_payload(slug)
        if data is None:
            raise Http404()
        return JsonResponse(data)


class ExamsRebuildApiView(View):
    def post(self, request, *args, **kwargs):
        if not request.user.is_authenticated or not request.user.is_superuser:
            return JsonResponse({'ok': False, 'error': 'forbidden'}, status=403)

        result = rebuild_exams_snapshots.delay()
        cache.set('exams:snapshot:last_task', result.id, 86400)
        return JsonResponse({
            'ok': True,
            'queued': True,
            'task_id': result.id,
            'task_url': task_status_url_by_id(
                result.id,
                message='Rebuilding exams snapshot...',
                redirect=reverse('exams_list'),
            ),
        })
