from uuid import uuid4

from django import forms
from django.contrib import admin
from django.contrib.auth.models import User
from django.contrib.flatpages.admin import FlatPageAdmin as OldFlatPageAdmin, FlatpageForm as OldFlatpageForm
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.forms import BaseInlineFormSet, ModelChoiceField, ModelForm
from django.shortcuts import redirect
from django.urls import NoReverseMatch, path, reverse, reverse_lazy
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from mptt.admin import DraggableMPTTAdmin
from reversion.admin import VersionAdmin

from judge.caching import NAVIGATION_BAR_CACHE_KEY
from judge.dblock import LockModel
from judge.models import Contest, NavigationBar, PinnedProblem, Problem, SiteContentSettings
from judge.utils.contest_export import ExportConfigError, load_catalog, token_for
from judge.views.select2 import Select2View
from judge.widgets import AdminHeavySelect2MultipleWidget, AdminHeavySelect2Widget, AdminMartorWidget


def pinned_problem_label(problem):
    return f'{problem.code} - {problem.name}'


class PinnedProblemChoiceField(ModelChoiceField):
    def label_from_instance(self, problem):
        label = pinned_problem_label(problem)
        if not problem.is_public or problem.is_organization_private:
            return f'{label} ({_("Unavailable for pinning")})'
        return label


class PinnedProblemSelect2View(Select2View):
    get_name = staticmethod(pinned_problem_label)

    def get_queryset(self):
        return Problem.get_public_problems().filter(Q(code__icontains=self.term) | Q(name__icontains=self.term)) \
                      .only('code', 'name').order_by('code')


class PinnedProblemForm(ModelForm):
    problem = PinnedProblemChoiceField(
        queryset=Problem.get_public_problems().only('code', 'name', 'is_public', 'is_organization_private'),
        label=_('Problem'),
        help_text=_('Search by problem code or name.'),
        widget=AdminHeavySelect2Widget(
            data_view='admin:judge_sitecontentsettings_pinned_problem_select2',
            attrs={'style': 'width: 100%'},
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            field = self.fields['problem']
            field.queryset = field.queryset | Problem.objects.filter(pk=self.instance.problem_id)

    def _get_validation_exclusions(self):
        # Check uniqueness across the submitted rows so existing positions can be exchanged.
        return [*super()._get_validation_exclusions(), 'site_content_settings']


class PinnedProblemFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        if {form.instance.pk for form in self.initial_forms} != {pin.pk for pin in self.get_queryset()}:
            raise ValidationError(_('The pinned problems changed. Reload the page and try again.'))

        positions = set()
        problem_ids = set()
        for form in self.forms:
            if not form.cleaned_data or self._should_delete_form(form):
                continue
            position = form.cleaned_data['position']
            problem_id = form.cleaned_data['problem'].pk
            if position in positions:
                form.add_error('position', _('Each pinned problem needs a different order number.'))
            if problem_id in problem_ids:
                form.add_error('problem', _('This problem is already pinned.'))
            positions.add(position)
            problem_ids.add(problem_id)


class PinnedProblemInline(admin.TabularInline):
    model = PinnedProblem
    form = PinnedProblemForm
    formset = PinnedProblemFormSet
    fields = ('problem', 'position')
    extra = 0
    max_num = PinnedProblem.MAX_COUNT

    def get_formset(self, request, obj=None, **kwargs):
        kwargs.setdefault('validate_max', True)
        return super().get_formset(request, obj, **kwargs)

    class Media:
        js = ('admin/js/pinned-problems.js',)


class SiteContentSettingsForm(ModelForm):
    export_contest = forms.CharField(
        label='Mã contest', required=False, max_length=Contest._meta.get_field('key').max_length,
        widget=forms.TextInput(attrs={'class': 'vTextField', 'autocapitalize': 'none', 'spellcheck': 'false'}),
        help_text='Nhập mã như clue_contest09. Hệ thống kiểm tra mã khi lưu.',
    )
    export_destinations = forms.MultipleChoiceField(
        label='Đích nhận', required=False, widget=forms.CheckboxSelectMultiple,
        help_text='Có thể chọn nhiều đích. Tiếp tục gửi kết quả chấm lại sau giờ thi đến khi chủ động tắt.',
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.export_contest_id:
            self.initial['export_contest'] = Contest.objects.filter(
                pk=self.instance.export_contest_id,
            ).values_list('key', flat=True).first()
        field = self.fields['export_destinations']
        try:
            self.catalog = load_catalog()
        except ExportConfigError:
            self.catalog = {}
            field.help_text = 'Lỗi danh mục đích trên máy chủ. Vẫn có thể tắt gửi.'
        previous = self.instance.export_destinations or {}
        self.initial['export_destinations'] = list(previous)
        field.choices = [(name, f'{name} — {route.url}') for name, route in self.catalog.items()]
        field.choices += [(name, f'{name} (không khả dụng)') for name in previous if name not in self.catalog]
        if not field.choices:
            field.help_text = 'Chưa có đích nhận khả dụng. Kiểm tra CONTEST_EXPORT_CONFIG trên máy chủ.'

    def clean_export_contest(self):
        key = self.cleaned_data['export_contest']
        if not key:
            return None
        try:
            return Contest.objects.only('id', 'key').get(key=key)
        except Contest.DoesNotExist:
            raise ValidationError('Không tìm thấy contest có mã này.', code='unknown_contest') from None

    def clean(self):
        data = super().clean()
        enabled = data.get('export_enabled')
        contest = data.get('export_contest')
        names = data.get('export_destinations', [])
        if enabled:
            if 'export_contest' in data and contest is None:
                self.add_error('export_contest', 'Nhập mã contest để gửi.')
            if not names:
                self.add_error('export_destinations', 'Chọn ít nhất một đích nhận.')
            for name in names:
                try:
                    token_for(self.catalog[name])
                except (KeyError, ExportConfigError):
                    self.add_error('export_destinations', f'Đích {name} chưa sẵn sàng. Kiểm tra cấu hình và khóa.')
        retain = (enabled and self.instance.export_enabled and contest and
                  self.instance.export_contest_id == contest.pk)
        old = self.instance.export_destinations if retain else {}
        if 'export_destinations' not in self.errors:
            data['export_destinations'] = {name: old.get(name) or uuid4().hex for name in names}
        return data

    class Meta:
        model = SiteContentSettings
        fields = ('welcome_enabled', 'welcome_title', 'welcome_body', 'exam_contribution_url',
                  'export_enabled', 'export_contest', 'export_destinations')
        widgets = {'welcome_body': AdminMartorWidget(attrs={'data-markdownfy-url': reverse_lazy('default_preview')})}


@admin.register(SiteContentSettings)
class SiteContentSettingsAdmin(admin.ModelAdmin):
    form = SiteContentSettingsForm
    inlines = (PinnedProblemInline,)
    fieldsets = (
        (_('Homepage welcome box'), {'fields': ('welcome_enabled', 'welcome_title', 'welcome_body')}),
        (_('Links'), {'fields': ('exam_contribution_url',)}),
        ('Gửi dữ liệu contest', {'fields': ('export_enabled', 'export_contest', 'export_destinations')}),
    )

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if request.method == 'POST':
            queryset = queryset.select_for_update()
        return queryset

    def save_formset(self, request, form, formset, change):
        pins = formset.save(commit=False)
        replaced_ids = [pin.pk for pin, _ in formset.changed_objects]
        removed_ids = [pin.pk for pin in formset.deleted_objects]
        # Clear the affected slots together so two rows can exchange positions in one save.
        PinnedProblem.objects.filter(pk__in=replaced_ids + removed_ids).delete()
        PinnedProblem.objects.bulk_create(pins)

    def get_urls(self):
        return [path('pinned-problem-select2/', self.admin_site.admin_view(self.pinned_problem_select2),
                     name='judge_sitecontentsettings_pinned_problem_select2')] + super().get_urls()

    def pinned_problem_select2(self, request):
        if not self.has_change_permission(request):
            raise PermissionDenied
        return PinnedProblemSelect2View.as_view()(request)

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        if not self.has_change_permission(request):
            raise PermissionDenied
        return redirect('admin:judge_sitecontentsettings_change', 1)


class NavigationBarAdmin(DraggableMPTTAdmin):
    list_display = DraggableMPTTAdmin.list_display + ('key', 'linked_path')
    fields = ('key', 'label', 'path', 'order', 'regex', 'parent')
    list_editable = ()  # Bug in SortableModelAdmin: 500 without list_editable being set
    mptt_level_indent = 20
    sortable = 'order'

    def __init__(self, *args, **kwargs):
        super(NavigationBarAdmin, self).__init__(*args, **kwargs)
        self.__save_model_calls = 0

    def linked_path(self, obj):
        return format_html('<a href="{0}" target="_blank">{0}</a>', obj.path)
    linked_path.short_description = _('link path')

    def save_model(self, request, obj, form, change):
        self.__save_model_calls += 1
        return super(NavigationBarAdmin, self).save_model(request, obj, form, change)

    def changelist_view(self, request, extra_context=None):
        self.__save_model_calls = 0
        with NavigationBar.objects.disable_mptt_updates():
            result = super(NavigationBarAdmin, self).changelist_view(request, extra_context)
        if self.__save_model_calls:
            with LockModel(write=(NavigationBar,)):
                NavigationBar.objects.rebuild()
            cache.delete(NAVIGATION_BAR_CACHE_KEY)
        return result


class FlatpageForm(OldFlatpageForm):
    class Meta(OldFlatpageForm.Meta):
        widgets = {'content': AdminMartorWidget(attrs={'data-markdownfy-url': reverse_lazy('flatpage_preview')})}


class FlatPageAdmin(VersionAdmin, OldFlatPageAdmin):
    form = FlatpageForm


class BlogPostForm(ModelForm):
    def __init__(self, *args, **kwargs):
        super(BlogPostForm, self).__init__(*args, **kwargs)
        if 'authors' in self.fields:
            # self.fields['authors'] does not exist when the user has only view permission on the model.
            self.fields['authors'].widget.can_add_related = False

        self.fields['organization'].widget.can_add_related = False

    class Meta:
        widgets = {
            'authors': AdminHeavySelect2MultipleWidget(data_view='profile_select2', attrs={'style': 'width: 100%'}),
            'content': AdminMartorWidget(attrs={'data-markdownfy-url': reverse_lazy('blog_preview')}),
            'summary': AdminMartorWidget(attrs={'data-markdownfy-url': reverse_lazy('blog_preview')}),
            'organization': AdminHeavySelect2Widget(data_view='organization_select2', attr={'style': 'width: 100%'}),
        }


class BlogPostAdmin(VersionAdmin):
    fieldsets = (
        (None, {'fields': ('title', 'slug', 'authors', 'organization', 'global_post',
                           'visible', 'sticky', 'publish_on')}),
        (_('Content'), {'fields': ('content', 'og_image')}),
        (_('Summary'), {'classes': ('collapse',), 'fields': ('summary',)}),
    )
    prepopulated_fields = {'slug': ('title',)}
    list_display = ('id', 'title', 'visible', 'global_post', 'sticky', 'publish_on')
    list_display_links = ('id', 'title')
    ordering = ('-publish_on',)
    form = BlogPostForm
    date_hierarchy = 'publish_on'

    def has_change_permission(self, request, obj=None):
        if obj is None:
            return request.user.has_perm('judge.change_blogpost')
        return obj.is_editable_by(request.user)


class SolutionForm(ModelForm):
    def __init__(self, *args, **kwargs):
        super(SolutionForm, self).__init__(*args, **kwargs)
        self.fields['authors'].widget.can_add_related = False

    class Meta:
        widgets = {
            'authors': AdminHeavySelect2MultipleWidget(data_view='profile_select2', attrs={'style': 'width: 100%'}),
            'problem': AdminHeavySelect2Widget(data_view='problem_select2', attrs={'style': 'width: 250px'}),
            'content': AdminMartorWidget(attrs={'data-markdownfy-url': reverse_lazy('solution_preview')}),
        }


class LicenseForm(ModelForm):
    class Meta:
        widgets = {'text': AdminMartorWidget(attrs={'data-markdownfy-url': reverse_lazy('license_preview')})}


class LicenseAdmin(admin.ModelAdmin):
    fields = ('key', 'link', 'name', 'display', 'icon', 'text')
    list_display = ('name', 'key')
    form = LicenseForm


class UserListFilter(admin.SimpleListFilter):
    title = _('user')
    parameter_name = 'user'

    def lookups(self, request, model_admin):
        return User.objects.filter(is_staff=True).values_list('id', 'username')

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(user_id=self.value(), user__is_staff=True)
        return queryset


class LogEntryAdmin(admin.ModelAdmin):
    readonly_fields = ('user', 'content_type', 'object_id', 'object_repr', 'action_flag', 'change_message')
    list_display = ('__str__', 'action_time', 'user', 'content_type', 'object_link')
    search_fields = ('object_repr', 'change_message')
    list_filter = (UserListFilter, 'content_type')
    list_display_links = None
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return obj is None and request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return False

    def object_link(self, obj):
        if obj.is_deletion():
            link = obj.object_repr
        else:
            ct = obj.content_type
            try:
                link = format_html('<a href="{1}">{0}</a>', obj.object_repr,
                                   reverse('admin:%s_%s_change' % (ct.app_label, ct.model), args=(obj.object_id,)))
            except NoReverseMatch:
                link = obj.object_repr
        return link
    object_link.admin_order_field = 'object_repr'
    object_link.short_description = _('object')

    def queryset(self, request):
        return super().queryset(request).prefetch_related('content_type')
