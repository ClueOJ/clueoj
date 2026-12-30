import json
import os
import zipfile
from operator import attrgetter, itemgetter

import pyotp
import webauthn
from django import forms
from django.conf import settings
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator, RegexValidator
from django.db.models import Q
from django.forms import BooleanField, CharField, ChoiceField, DateInput, Form, ModelForm, MultipleChoiceField, \
    formset_factory, inlineformset_factory
from django.forms.widgets import DateTimeInput
from django.template.defaultfilters import filesizeformat
from django.template.loader import get_template
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _, ngettext_lazy

from django_ace import AceWidget
from judge.contest_format.vnoj import VNOJContestFormat
from judge.models import BlogPost, Contest, ContestAnnouncement, ContestProblem, Language, LanguageLimit, \
    ExamCategory, ExamHostLocation, ExamProvince, ExamTag, Organization, Problem, Profile, Solution, Submission, \
    WebAuthnCredential
from judge.utils.contest_results import validate_contest_problems
from judge.utils.organization import OrganizationContestDurationError, get_organization_code_prefix, \
    get_organization_problem_code_prefix, has_organization_code_prefix, validate_organization_contest_duration
from judge.utils.organization_slug import format_slug_change_time, slug_change_available_at
from judge.widgets import HeavyPreviewPageDownWidget, HeavySelect2MultipleWidget, HeavySelect2Widget, MartorWidget, \
    Select2MultipleWidget, Select2Widget
from judge.widgets.statement import StatementFileInput

TOTP_CODE_LENGTH = 6
FREE_ORGANIZATION_PLAN_MESSAGE = _('Tổ chức đang sử dụng gói miễn phí, không thể sử dụng tính năng này')

two_factor_validators_by_length = {
    TOTP_CODE_LENGTH: {
        'regex_validator': RegexValidator(
            f'^[0-9]{{{TOTP_CODE_LENGTH}}}$',
            format_lazy(ngettext_lazy('Two-factor authentication tokens must be {count} decimal digit.',
                                      'Two-factor authentication tokens must be {count} decimal digits.',
                                      TOTP_CODE_LENGTH), count=TOTP_CODE_LENGTH),
        ),
        'verify': lambda code, profile: not profile.check_totp_code(code),
        'err': _('Invalid two-factor authentication token.'),
    },
    16: {
        'regex_validator': RegexValidator('^[A-Z0-9]{16}$', _('Scratch codes must be 16 Base32 characters.')),
        'verify': lambda code, profile: code not in json.loads(profile.scratch_codes),
        'err': _('Invalid scratch code.'),
    },
}


class ProfileForm(ModelForm):
    test_site = forms.BooleanField(label=_('Enable experimental features'), initial=False, required=False)

    class Meta:
        model = Profile
        fields = ['about', 'display_badge', 'organizations', 'timezone', 'language', 'ace_theme',
                  'site_theme', 'user_script']
        widgets = {
            'display_badge': Select2Widget(attrs={'style': 'width:200px'}),
            'timezone': Select2Widget(attrs={'style': 'width:200px'}),
            'language': Select2Widget(attrs={'style': 'width:200px'}),
            'ace_theme': Select2Widget(attrs={'style': 'width:200px'}),
            'site_theme': Select2Widget(attrs={'style': 'width:200px'}),
        }

        # Make sure that users cannot change their `about` in contest mode
        # because the user can put the solution in that profile
        if settings.VNOJ_OFFICIAL_CONTEST_MODE:
            fields.remove('about')

        has_math_config = bool(settings.MATHOID_URL)
        if has_math_config:
            fields.append('math_engine')
            widgets['math_engine'] = Select2Widget(attrs={'style': 'width:200px'})

        if HeavyPreviewPageDownWidget is not None:
            widgets['about'] = HeavyPreviewPageDownWidget(
                preview=reverse_lazy('profile_preview'),
                attrs={'style': 'max-width:700px;min-width:700px;width:700px'},
            )

    def clean_about(self):
        if 'about' in self.changed_data and not self.instance.has_enough_solves:
            raise ValidationError(_('You must solve at least %d problems before you can update your profile.')
                                  % settings.VNOJ_INTERACT_MIN_PROBLEM_COUNT)
        return self.cleaned_data['about']

    def clean(self):
        organizations = self.cleaned_data.get('organizations') or []
        max_orgs = settings.DMOJ_USER_MAX_ORGANIZATION_COUNT

        if sum(org.is_open for org in organizations) > max_orgs:
            raise ValidationError(ngettext_lazy('You may not be part of more than {count} public organization.',
                                                'You may not be part of more than {count} public organizations.',
                                                max_orgs).format(count=max_orgs))

        current_org_ids = set()
        if self.instance and self.instance.pk:
            current_org_ids = set(self.instance.organizations.values_list('id', flat=True))

        for organization in organizations:
            if organization.id in current_org_ids:
                continue
            member_limit = organization.get_member_limit()
            if member_limit is not None and organization.members.count() >= member_limit:
                raise ValidationError(
                    _('Organization "%(name)s" has reached its member limit (%(limit)d).') % {
                        'name': organization.name,
                        'limit': member_limit,
                    },
                )

        return self.cleaned_data

    def __init__(self, *args, **kwargs):
        user = kwargs.pop('user', None)
        super(ProfileForm, self).__init__(*args, **kwargs)

        self.fields['display_badge'].required = False
        self.fields['display_badge'].queryset = self.instance.badges.all()
        if not self.fields['display_badge'].queryset:
            self.fields.pop('display_badge')

        if not user.has_perm('judge.edit_all_organization'):
            self.fields['organizations'].queryset = Organization.objects.filter(
                Q(is_open=True, is_unlisted=False) | Q(id__in=user.profile.organizations.all()),
            )
        if not self.fields['organizations'].queryset:
            self.fields.pop('organizations')


class UserForm(ModelForm):
    class Meta:
        model = User
        fields = ['first_name']

        # In contest mode, we don't want user to change their name.
        if settings.VNOJ_OFFICIAL_CONTEST_MODE:
            fields.remove('first_name')


class ProposeProblemSolutionForm(ModelForm):
    class Meta:
        model = Solution
        fields = ('is_public', 'publish_on', 'authors', 'content')
        widgets = {
            'authors': HeavySelect2MultipleWidget(data_view='profile_select2', attrs={'style': 'width: 100%'}),
            'content': MartorWidget(attrs={'data-markdownfy-url': reverse_lazy('solution_preview')}),
            'publish_on': DateInput(attrs={'type': 'date'}),
        }


class LanguageLimitForm(ModelForm):
    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop('user', None)
        super(LanguageLimitForm, self).__init__(*args, **kwargs)

    def clean_time_limit(self):
        has_high_perm = self.user and self.user.has_perm('judge.high_problem_timelimit')
        timelimit = self.cleaned_data['time_limit']
        if timelimit and timelimit > settings.VNOJ_PROBLEM_TIMELIMIT_LIMIT and not has_high_perm:
            raise forms.ValidationError(_('You cannot set time limit higher than %d seconds')
                                        % settings.VNOJ_PROBLEM_TIMELIMIT_LIMIT,
                                        'problem_timelimit_too_long')
        return self.cleaned_data['time_limit']

    class Meta:
        model = LanguageLimit
        fields = ('language', 'time_limit', 'memory_limit')
        widgets = {
            'language': Select2Widget(attrs={'style': 'width:200px'}),
        }


class ProblemEditForm(ModelForm):
    statement_file = forms.FileField(
        required=False,
        validators=[FileExtensionValidator(allowed_extensions=settings.PDF_STATEMENT_SAFE_EXTS)],
        help_text=_('Maximum file size is %s.') % filesizeformat(settings.PDF_STATEMENT_MAX_FILE_SIZE),
        widget=StatementFileInput(attrs={'accept': 'application/pdf'}),
        label=_('Statement file'),
    )
    remove_statement = forms.BooleanField(required=False, initial=False, widget=forms.HiddenInput)
    required_css_class = 'required'

    def __init__(self, *args, **kwargs):
        self.org_pk = org_pk = kwargs.pop('org_pk', None)
        self.user = kwargs.pop('user', None)
        super(ProblemEditForm, self).__init__(*args, **kwargs)

        if self.instance.pk and self.instance.pdf_url:
            self.fields['statement_file'].widget.pdf_url = self.instance.absolute_pdf_url
        else:
            self.fields.pop('remove_statement')

        # Only superuser can attach exam tags to problems.
        if not (self.user and self.user.is_superuser):
            self.fields.pop('exam_tags', None)
            self.fields.pop('is_official_test', None)

        # Only allow to public/private problem in organization
        if org_pk is None:
            self.fields.pop('is_public')
        else:
            self.fields['testers'].label = _('Private users')
            self.fields['testers'].help_text = _('If private, only these users may see the problem.')
            self.fields['testers'].widget.data_view = None
            self.fields['testers'].widget.data_url = reverse('organization_profile_select2',
                                                             args=(org_pk, ))

        self.fields['testers'].help_text = \
            str(self.fields['testers'].help_text) + ' ' + \
            str(_('You can paste a list of usernames into this box.'))

    def clean_code(self, **kwargs):
        code = self.cleaned_data['code']
        if self.org_pk is None or (self.instance.pk and code == self.instance.code):
            return code
        org = Organization.objects.get(pk=self.org_pk)
        prefix = get_organization_problem_code_prefix(org.slug)
        if not code.startswith(prefix):
            raise forms.ValidationError(_('Problem id code must starts with `%s`') % (prefix, ),
                                        'problem_id_invalid_prefix')
        return code

    def clean_statement_file(self):
        content = self.files.get('statement_file', None)
        if content is not None:
            if content.size > settings.PDF_STATEMENT_MAX_FILE_SIZE:
                raise forms.ValidationError(_('File size is too big! Maximum file size is %s') %
                                            filesizeformat(settings.PDF_STATEMENT_MAX_FILE_SIZE),
                                            'big_file_size')
            if self.user and not self.user.has_perm('judge.upload_file_statement'):
                raise forms.ValidationError(_("You don't have permission to upload file-type statement."),
                                            'pdf_upload_permission_denined')

        return content

    def clean_time_limit(self):
        has_high_perm = self.user and self.user.has_perm('judge.high_problem_timelimit')
        timelimit = self.cleaned_data['time_limit']
        if timelimit and timelimit > settings.VNOJ_PROBLEM_TIMELIMIT_LIMIT and not has_high_perm:
            raise forms.ValidationError(_('You cannot set time limit higher than %d seconds')
                                        % settings.VNOJ_PROBLEM_TIMELIMIT_LIMIT,
                                        'problem_timelimit_too_long')
        return self.cleaned_data['time_limit']

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get('remove_statement') and self.files.get('statement_file') is not None:
            self.add_error('statement_file', _('Choose one action: upload a new statement or remove the current statement.'))
        if not (self.user and self.user.is_superuser):
            cleaned_data.pop('exam_tags', None)
            cleaned_data.pop('is_official_test', None)
        return cleaned_data

    class Meta:
        model = Problem
        fields = ['is_public', 'code', 'name', 'time_limit', 'memory_limit', 'points', 'partial',
                  'is_official_test', 'statement_file', 'source', 'types', 'group', 'testcase_visibility_mode',
                  'description', 'testers', 'exam_tags']
        widgets = {
            'types': Select2MultipleWidget,
            'group': Select2Widget,
            'testcase_visibility_mode': Select2Widget,
            'description': MartorWidget(attrs={'data-markdownfy-url': reverse_lazy('problem_preview')}),
            'testers': HeavySelect2MultipleWidget(
                data_view='profile_select2',
                attrs={'style': 'width: 100%'},
            ),
            'exam_tags': HeavySelect2MultipleWidget(
                data_view='examtag_select2',
                attrs={'style': 'width: 100%'},
            ),
        }
        help_texts = {
            'is_public': _(
                'If public, all members in organization can view it. <strong>Set it as private '
                'if you want to use it in a contest, otherwise, users can see the problem '
                'even if they do not join the contest!</strong>'),
            'code': _('Problem code, e.g: voi19_post'),
            'name': _('The full name of the problem, '
                      'as shown in the problem list. For example: VOI19 - A cong B'),
            'points': _('Points for the problem, from 0 to 200.'),
        }
        error_messages = {
            'code': {
                'invalid': _('Only accept alphanumeric characters (a-z, 0-9) and underscore (_)'),
            },
        }


class ProposeProblemSolutionFormSet(inlineformset_factory(Problem, Solution, form=ProposeProblemSolutionForm)):
    pass


class LanguageLimitFormSet(inlineformset_factory(Problem, LanguageLimit, form=LanguageLimitForm, can_delete=True)):
    pass


class UserDownloadDataForm(Form):
    comment_download = BooleanField(required=False, label=_('Download comments?'))
    submission_download = BooleanField(required=False, label=_('Download submissions?'))
    submission_problem_glob = CharField(initial='*', label=_('Filter by problem code glob:'), max_length=100)
    submission_results = MultipleChoiceField(
        required=False,
        widget=Select2MultipleWidget(
            attrs={'style': 'width: 260px', 'data-placeholder': _('Leave empty to include all submissions')},
        ),
        choices=sorted(map(itemgetter(0, 0), Submission.RESULT)),
        label=_('Filter by result:'),
    )

    def clean(self):
        can_download = ('comment_download', 'submission_download')
        if not any(self.cleaned_data[v] for v in can_download):
            raise ValidationError(_('Please select at least one thing to download.'))
        return self.cleaned_data

    def clean_submission_problem_glob(self):
        if not self.cleaned_data['submission_download']:
            return '*'
        return self.cleaned_data['submission_problem_glob']

    def clean_submission_result(self):
        if not self.cleaned_data['submission_download']:
            return ()
        return self.cleaned_data['submission_result']


class ContestDownloadDataForm(Form):
    submission_download = BooleanField(required=False, initial=True, label=_('Download submissions?'))
    submission_problem_glob = CharField(initial='*', label=_('Filter by problem code glob:'), max_length=100)
    submission_results = MultipleChoiceField(
        required=False,
        widget=Select2MultipleWidget(
            attrs={'style': 'width: 260px', 'data-placeholder': _('Leave empty to include all submissions')},
        ),
        choices=sorted(map(itemgetter(0, 0), Submission.RESULT)),
        label=_('Filter by result:'),
    )

    def clean(self):
        can_download = ('submission_download',)
        print(can_download)
        if not any(self.cleaned_data[v] for v in can_download):
            raise ValidationError(_('Please select at least one thing to download.'))
        return self.cleaned_data

    def clean_submission_problem_glob(self):
        if not self.cleaned_data['submission_download']:
            return '*'
        return self.cleaned_data['submission_problem_glob']

    def clean_submission_result(self):
        if not self.cleaned_data['submission_download']:
            return ()
        return self.cleaned_data['submission_result']


class ProblemSubmitForm(ModelForm):
    source = CharField(max_length=65536, required=False, widget=AceWidget(theme='twilight', no_ace_media=True))
    submission_file = forms.FileField(
        label=_('Source file'),
        required=False,
    )
    judge = ChoiceField(choices=(), widget=forms.HiddenInput(), required=False)

    def clean(self):
        cleaned_data = super(ProblemSubmitForm, self).clean()
        language = cleaned_data.get('language')
        if language is not None and 'judge' in cleaned_data:
            judge = cleaned_data['judge']
            if judge and language.pk not in self.judge_languages[judge]:
                self.add_error('judge', _('The selected judge does not support this language.'))
            elif not judge and language.pk in self.manual_language_ids:
                self.add_error('judge', _('Select a judge for this language.'))
        self.check_submission()
        return cleaned_data

    def check_submission(self):
        source = self.cleaned_data.get('source', '')
        content = self.files.get('submission_file', None)
        lang_obj = self.cleaned_data.get('language')
        if lang_obj is None:
            return

        if (source != '' and content is not None) or (source == '' and content is None) or \
                (source != '' and lang_obj.file_only) or (content == '' and not lang_obj.file_only):
            raise forms.ValidationError(_('Source code/file is missing or redundant. Please try again'))

        if content:
            max_file_size = lang_obj.file_size_limit * 1024 * 1024
            ext = os.path.splitext(content.name)[1][1:]

            if ext.lower() != lang_obj.extension.lower():
                raise forms.ValidationError(_('Wrong file type for language %(lang)s, expected %(lang_ext)s'
                                              ', found %(ext)s')
                                            % {'lang': lang_obj, 'lang_ext': lang_obj.extension, 'ext': ext})

            elif content.size > max_file_size:
                raise forms.ValidationError(_('File size is too big! Maximum file size is %s')
                                            % filesizeformat(max_file_size))

            if lang_obj.key == 'SCRATCH':
                try:
                    archive = zipfile.ZipFile(content.file)
                    info = archive.getinfo('project.json')
                    if info.file_size > max_file_size:
                        raise forms.ValidationError(_('project.json is too big! Maximum file size is %s')
                                                    % filesizeformat(max_file_size))

                    self.files['submission_file'].file = archive.open('project.json')
                except (zipfile.BadZipFile, KeyError):
                    pass

    def __init__(self, *args, judges=(), **kwargs):
        super(ProblemSubmitForm, self).__init__(*args, **kwargs)
        self.judge_languages = {}
        self.manual_language_ids = set()
        self.fields['language'].empty_label = None
        self.fields['language'].label_from_instance = attrgetter('display_name')
        self.fields['language'].queryset = Language.objects.filter(judges__online=True).distinct()

        if judges:
            choices = []
            for judge in judges:
                languages = [language.pk for language in judge.runtimes.all()]
                self.judge_languages[judge.name] = languages
                label = judge.name
                if judge.manual_only:
                    self.manual_language_ids.update(languages)
                    label = _('%(name)s (manual only)') % {'name': judge.name}
                choices.append((judge.name, label))
            self.fields['judge'].widget = Select2Widget(
                attrs={'style': 'width: 210px', 'data-placeholder': _('Automatic'), 'aria-label': _('Judge')},
            )
            self.fields['judge'].choices = choices

    class Meta:
        model = Submission
        fields = ['language']


class SendNotificationForm(Form):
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

    def __init__(self, *args, organization=False, **kwargs):
        super().__init__(*args, **kwargs)
        if organization:
            self.fields['send_to_all'].label = _('Send to all organization members except yourself')
            self.fields['usernames'].help_text = _('Enter one username per line. Non-members will be skipped.')

    def clean_usernames(self):
        usernames = [line.strip() for line in self.cleaned_data['usernames'].splitlines()]
        return list(dict.fromkeys(username for username in usernames if username))

    def clean(self):
        cleaned_data = super().clean()
        if not cleaned_data.get('send_to_all') and cleaned_data.get('usernames') == []:
            self.add_error('usernames', _('Enter at least one username.'))
        return cleaned_data


class OrganizationForm(ModelForm):
    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop('user', None)
        super(OrganizationForm, self).__init__(*args, **kwargs)
        if self.user is not None and not self.user.is_superuser:
            self.fields.pop('paid_until', None)
            self.fields['admins'].required = False
            self.fields['admins'].initial = [self.user.profile.pk]

    def clean_admins(self):
        admins = self.cleaned_data.get('admins')
        admins = admins or Profile.objects.none()
        if self.user is not None and not self.user.is_superuser:
            profile_qs = Profile.objects.filter(pk=self.user.profile.pk)
            admins = (admins | profile_qs).distinct()

        if self.instance and self.instance.pk:
            member_limit = self.instance.get_member_limit()
            if member_limit is not None:
                existing_member_ids = set(self.instance.members.values_list('pk', flat=True))
                added_admin_count = admins.exclude(pk__in=existing_member_ids).count()
                if self.instance.members.count() + added_admin_count > member_limit:
                    raise ValidationError(
                        _('Organization has reached its member limit (%(limit)d).') % {'limit': member_limit},
                    )

        return admins

    class Meta:
        model = Organization
        fields = ['name', 'about', 'is_unlisted', 'logo_override_image', 'paid_until', 'admins']
        widgets = {'paid_until': DateInput(format='%Y-%m-%d', attrs={'type': 'date'})}
        if HeavyPreviewPageDownWidget is not None:
            widgets['about'] = HeavyPreviewPageDownWidget(preview=reverse_lazy('organization_preview'))
        if HeavySelect2MultipleWidget is not None:
            widgets.update({
                'admins': HeavySelect2MultipleWidget(
                    data_view='profile_select2',
                    attrs={'style': 'width: 100%'},
                ),
            })


class OrganizationEditForm(OrganizationForm):
    MAX_ADMINS = 6
    admin_limit_message = _('An organization can have at most %(limit)d administrators.')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['admins'].help_text = self.admin_limit_message % {'limit': self.MAX_ADMINS}
        available_at = slug_change_available_at(self.instance)
        if available_at and timezone.now() < available_at:
            self.fields['slug'].help_text = _('You can change this slug again on %(time)s.') % {
                'time': format_slug_change_time(available_at),
            }
        else:
            self.fields['slug'].help_text = _(
                'If the new slug changes a prefix, the corresponding problem codes or contest keys also change. '
                'You can change the slug once every 7 days.',
            )

    def clean_admins(self):
        admins = super().clean_admins()
        if admins.count() > self.MAX_ADMINS:
            raise ValidationError(
                self.admin_limit_message, code='too_many_admins', params={'limit': self.MAX_ADMINS},
            )
        return admins

    class Meta(OrganizationForm.Meta):
        fields = ['name', 'slug', *OrganizationForm.Meta.fields[1:]]


class CustomAuthenticationForm(AuthenticationForm):
    def __init__(self, *args, **kwargs):
        super(CustomAuthenticationForm, self).__init__(*args, **kwargs)
        self.fields['username'].widget.attrs.update({'placeholder': _('Username')})
        self.fields['password'].widget.attrs.update({'placeholder': _('Password')})

        self.has_google_auth = self._has_social_auth('GOOGLE_OAUTH2')
        self.has_facebook_auth = self._has_social_auth('FACEBOOK')
        self.has_github_auth = self._has_social_auth('GITHUB_SECURE')

    def _has_social_auth(self, key):
        return (getattr(settings, 'SOCIAL_AUTH_%s_KEY' % key, None) and
                getattr(settings, 'SOCIAL_AUTH_%s_SECRET' % key, None))

    def clean(self):
        username = self.cleaned_data.get('username')
        try:
            user = User.objects.get(username=username)
        except User.DoesNotExist:
            user = None
        if user is not None:
            self.confirm_login_allowed(user)
        return super(CustomAuthenticationForm, self).clean()

    def confirm_login_allowed(self, user):
        if not user.is_active and user.profile.ban_reason:
            raise forms.ValidationError(
                _('This account has been banned. Reason: %s') % user.profile.ban_reason,
                code='banned',
            )
        super(CustomAuthenticationForm, self).confirm_login_allowed(user)


class UserBanForm(Form):
    ban_reason = CharField()


class NoAutoCompleteCharField(forms.CharField):
    def widget_attrs(self, widget):
        attrs = super(NoAutoCompleteCharField, self).widget_attrs(widget)
        attrs['autocomplete'] = 'off'
        return attrs


class TOTPForm(Form):
    TOLERANCE = settings.DMOJ_TOTP_TOLERANCE_HALF_MINUTES

    totp_or_scratch_code = NoAutoCompleteCharField(required=False, widget=forms.TextInput(attrs={'autofocus': True}))

    def __init__(self, *args, **kwargs):
        self.profile = kwargs.pop('profile')
        super().__init__(*args, **kwargs)

    def clean(self):
        totp_or_scratch_code = self.cleaned_data.get('totp_or_scratch_code')
        try:
            validator = two_factor_validators_by_length[len(totp_or_scratch_code)]
        except KeyError:
            raise ValidationError(_('Invalid code length.'))
        validator['regex_validator'](totp_or_scratch_code)
        if validator['verify'](totp_or_scratch_code, self.profile):
            raise ValidationError(validator['err'])


class TOTPEnableForm(TOTPForm):
    def __init__(self, *args, **kwargs):
        self.totp_key = kwargs.pop('totp_key')
        super().__init__(*args, **kwargs)

    def clean(self):
        totp_validate = two_factor_validators_by_length[TOTP_CODE_LENGTH]
        code = self.cleaned_data.get('totp_or_scratch_code')
        totp_validate['regex_validator'](code)
        if not pyotp.TOTP(self.totp_key).verify(code, valid_window=settings.DMOJ_TOTP_TOLERANCE_HALF_MINUTES):
            raise ValidationError(totp_validate['err'])


class TwoFactorLoginForm(TOTPForm):
    webauthn_response = forms.CharField(widget=forms.HiddenInput(), required=False)

    def __init__(self, *args, **kwargs):
        self.webauthn_challenge = kwargs.pop('webauthn_challenge')
        self.webauthn_origin = kwargs.pop('webauthn_origin')
        super().__init__(*args, **kwargs)

    def clean(self):
        totp_or_scratch_code = self.cleaned_data.get('totp_or_scratch_code')
        if self.profile.is_webauthn_enabled and self.cleaned_data.get('webauthn_response'):
            if len(self.cleaned_data['webauthn_response']) > 65536:
                raise ValidationError(_('Invalid WebAuthn response.'))

            if not self.webauthn_challenge:
                raise ValidationError(_('No WebAuthn challenge issued.'))

            response = json.loads(self.cleaned_data['webauthn_response'])
            try:
                credential = self.profile.webauthn_credentials.get(cred_id=response.get('id', ''))
            except WebAuthnCredential.DoesNotExist:
                raise ValidationError(_('Invalid WebAuthn credential ID.'))

            user = credential.webauthn_user
            # Work around a useless check in the webauthn package.
            user.credential_id = credential.cred_id
            assertion = webauthn.WebAuthnAssertionResponse(
                webauthn_user=user,
                assertion_response=response.get('response'),
                challenge=self.webauthn_challenge,
                origin=self.webauthn_origin,
                uv_required=False,
            )

            try:
                sign_count = assertion.verify()
            except Exception as e:
                raise ValidationError(str(e))

            credential.counter = sign_count
            credential.save(update_fields=['counter'])
        elif totp_or_scratch_code:
            if self.profile.is_totp_enabled and self.profile.check_totp_code(totp_or_scratch_code):
                return
            elif self.profile.scratch_codes and totp_or_scratch_code in json.loads(self.profile.scratch_codes):
                scratch_codes = json.loads(self.profile.scratch_codes)
                scratch_codes.remove(totp_or_scratch_code)
                self.profile.scratch_codes = json.dumps(scratch_codes)
                self.profile.save(update_fields=['scratch_codes'])
                return
            elif self.profile.is_totp_enabled:
                raise ValidationError(_('Invalid two-factor authentication token or scratch code.'))
            else:
                raise ValidationError(_('Invalid scratch code.'))
        else:
            raise ValidationError(_('Must specify either totp_token or webauthn_response.'))


class ProblemCloneForm(Form):
    code = CharField(max_length=32, validators=[RegexValidator('^[a-z0-9_]+$', _('Problem code must be ^[a-z0-9_]+$'))])

    def clean_code(self):
        code = self.cleaned_data['code']
        if Problem.objects.filter(code=code).exists():
            raise ValidationError(_('Problem with code already exists.'))
        return code


class ProblemImportPolygonForm(Form):
    code = CharField(max_length=32, validators=[RegexValidator('^[a-z0-9_]+$', _('Problem code must be ^[a-z0-9_]+$'))])
    package = forms.FileField(
        label=_('Package'),
        validators=[FileExtensionValidator(allowed_extensions=['zip'])],
        widget=forms.FileInput(attrs={'accept': 'application/zip'}),
    )
    ignore_zero_point_batches = forms.BooleanField(required=False, initial=True, label=_('Ignore zero-point batches'))
    ignore_zero_point_cases = forms.BooleanField(required=False, initial=True, label=_('Ignore zero-point cases'))
    override_statements = forms.BooleanField(
        required=False,
        initial=True,
        label=_('Override statements and tutorial'),
    )
    append_main_solution_to_tutorial = forms.BooleanField(
        required=False,
        initial=True,
        label=_('Append main solution to tutorial'),
    )
    main_tutorial_language = forms.CharField(required=False)
    exam_tags = forms.ModelMultipleChoiceField(
        required=False,
        queryset=ExamTag.objects.none(),
        label=_('Exam tags'),
        widget=HeavySelect2MultipleWidget(
            data_view='examtag_select2',
            attrs={'style': 'width: 100%'},
        ),
    )
    exam_points = forms.FloatField(
        required=False,
        min_value=0,
        label=_('Exam points'),
        help_text=_('If set, apply this point value to selected exam tags for this problem.'),
    )
    create_exam_tag = forms.BooleanField(required=False, label=_('Create a new exam tag'))
    new_exam_tag_slug = forms.CharField(
        required=False,
        max_length=64,
        validators=[
            RegexValidator(
                r'^[a-z0-9-]+$',
                _('Exam slug must contain lowercase letters, numbers, and hyphens only.'),
            ),
        ],
        label=_('New exam tag slug'),
    )
    new_exam_tag_name = forms.CharField(required=False, max_length=200, label=_('New exam tag name'))
    new_exam_tag_expected_count = forms.IntegerField(required=False, min_value=0, initial=0, label=_('Expected problems'))
    new_exam_tag_year = forms.TypedChoiceField(
        required=False,
        choices=(),
        coerce=int,
        empty_value=None,
        label=_('Year'),
    )
    new_exam_tag_exam_date = forms.DateField(required=False, widget=DateInput(attrs={'type': 'date'}), label=_('Exam date'))
    new_exam_tag_exam_type = forms.CharField(required=False, max_length=64, label=_('Exam type'))
    new_exam_tag_province = forms.ChoiceField(required=False, choices=(), label=_('Participant scope'))
    new_exam_tag_host_location = forms.ChoiceField(
        required=False, choices=(), label=_('Host location'),
        help_text=_('Optional; leave blank to update later.'),
    )
    new_exam_tag_category = forms.ModelChoiceField(
        required=False,
        queryset=ExamCategory.objects.none(),
        label=_('Category'),
    )
    new_exam_tag_new_category = forms.CharField(required=False, max_length=64, label=_('New category'))
    new_exam_tag_status_note = forms.CharField(required=False, max_length=128, label=_('Status note'))
    new_exam_tag_is_public = forms.BooleanField(required=False, initial=True, label=_('Exam tag is public'))
    new_exam_tag_sort_order = forms.IntegerField(required=False, initial=0, label=_('Exam tag sort order'))
    do_update = forms.BooleanField(required=False, initial=False, disabled=True, widget=forms.HiddenInput())

    def __init__(self, code=None, *args, **kwargs):
        self.org_pk = kwargs.pop('org_pk', None)
        self.user = kwargs.pop('user', None)
        self.enable_exam_tags = kwargs.pop('enable_exam_tags', True)
        super(ProblemImportPolygonForm, self).__init__(*args, **kwargs)
        exam_tag_field_names = (
            'exam_tags', 'exam_points', 'create_exam_tag', 'new_exam_tag_slug', 'new_exam_tag_name',
            'new_exam_tag_expected_count', 'new_exam_tag_year', 'new_exam_tag_exam_date', 'new_exam_tag_exam_type',
            'new_exam_tag_province', 'new_exam_tag_host_location', 'new_exam_tag_category',
            'new_exam_tag_new_category', 'new_exam_tag_status_note',
            'new_exam_tag_is_public', 'new_exam_tag_sort_order',
        )
        if code is not None:
            self.fields['code'].initial = code
            self.fields['code'].disabled = True
            self.fields['do_update'].initial = True
        else:
            self.fields.pop('override_statements', None)

        # Exam tags are only used for public/global problems.
        if not self.enable_exam_tags or self.org_pk is not None:
            for field_name in exam_tag_field_names:
                self.fields.pop(field_name, None)
        elif self.user and self.user.is_superuser:
            self.fields['exam_tags'].queryset = ExamTag.objects.order_by('-year', 'sort_order', 'name', 'slug')

            current_year = timezone.now().year
            existing_years = list(ExamTag.objects.exclude(year__isnull=True).values_list('year', flat=True))
            floor_year = min(existing_years) if existing_years else current_year - 20
            floor_year = min(floor_year, current_year - 20)
            year_values = list(range(current_year + 1, floor_year - 1, -1))
            self.fields['new_exam_tag_year'].choices = [('', '---------')] + [(year, str(year)) for year in year_values]

            provinces = list(
                ExamProvince.objects.filter(is_active=True).order_by('sort_order', 'name').values_list('name', flat=True),
            )
            self.fields['new_exam_tag_province'].choices = [('', '---------')] + [(name, name) for name in provinces]

            host_names = ExamHostLocation.objects.filter(is_active=True).values_list('name', flat=True)
            self.fields['new_exam_tag_host_location'].choices = [('', '---------')] + [
                (name, name) for name in host_names
            ]

            self.fields['new_exam_tag_category'].queryset = ExamCategory.objects.filter(is_active=True).order_by(
                'sort_order',
                'name',
            )
        else:
            for field_name in exam_tag_field_names:
                self.fields.pop(field_name, None)

    def clean_code(self):
        code = self.cleaned_data['code']
        if self.org_pk is None:
            return code

        org = Organization.objects.get(pk=self.org_pk)
        prefix = get_organization_problem_code_prefix(org.slug)
        if not code.startswith(prefix):
            raise forms.ValidationError(
                _('Problem id code must starts with `%s`') % (prefix,),
                'problem_id_invalid_prefix',
            )
        return code

    def clean_package(self):
        package = self.cleaned_data['package']
        if not zipfile.is_zipfile(package):
            raise forms.ValidationError(_('Package must be a ZIP file.'))
        package.seek(0)
        return package

    def clean_new_exam_tag_new_category(self):
        return (self.cleaned_data.get('new_exam_tag_new_category') or '').strip()

    def clean(self):
        cleaned_data = super().clean()
        if not (self.user and self.user.is_superuser):
            return cleaned_data

        if cleaned_data.get('create_exam_tag'):
            slug = (cleaned_data.get('new_exam_tag_slug') or '').strip()
            name = (cleaned_data.get('new_exam_tag_name') or '').strip()
            if not slug:
                self.add_error('new_exam_tag_slug', _('This field is required.'))
            if not name:
                self.add_error('new_exam_tag_name', _('This field is required.'))
            if slug and ExamTag.objects.filter(slug=slug).exists():
                self.add_error('new_exam_tag_slug', _('Exam tag slug already exists.'))

        return cleaned_data


class ProblemImportPolygonStatementForm(Form):
    polygon_language = forms.CharField()
    site_language = forms.CharField()


class ProblemImportPolygonStatementFormSet(formset_factory(ProblemImportPolygonStatementForm, extra=0)):
    pass


class ContestAnnouncementForm(forms.ModelForm):
    class Meta:
        model = ContestAnnouncement
        fields = ['title', 'description']
        widgets = {
            'description': MartorWidget(attrs={'style': 'width: 100%'}),
        }


class ContestCloneForm(Form):
    key = CharField(max_length=32, validators=[RegexValidator('^[a-z0-9_]+$', _('Contest id must be ^[a-z0-9_]+$'))])

    def clean_key(self):
        key = self.cleaned_data['key']
        if Contest.objects.filter(key=key).exists():
            raise ValidationError(_('Contest with key already exists.'))
        return key


class ProposeContestProblemForm(ModelForm):
    def __init__(self, *args, show_hidden_subtasks=True, **kwargs):
        self.org_pk = kwargs.pop('org_pk', None)
        self.organization = None
        super(ProposeContestProblemForm, self).__init__(*args, **kwargs)
        if not show_hidden_subtasks:
            self.fields.pop('hidden_subtasks', None)

        if self.org_pk is not None:
            self.organization = Organization.objects.filter(pk=self.org_pk).first()
            if self.organization is not None and self.organization.is_free_plan:
                self.fields['problem'].widget.data_view = None
                self.fields['problem'].widget.data_url = '%s?org_pk=%s' % (reverse('problem_select2'), self.org_pk)

    def clean_problem(self):
        problem = self.cleaned_data['problem']
        if self.organization is not None and not self.organization.can_use_problem_in_contest(problem):
            raise ValidationError(FREE_ORGANIZATION_PLAN_MESSAGE)
        return problem

    class Meta:
        model = ContestProblem
        verbose_name = _('Problem')
        verbose_name_plural = 'Problems'
        fields = (
            'problem', 'points', 'order', 'max_submissions', 'hidden_subtasks',
        )

        widgets = {
            'problem': HeavySelect2Widget(data_view='problem_select2', attrs={'style': 'width: 100%'}),
        }


class ContestProblemFormSet(forms.BaseInlineFormSet):
    """Apply edits to the saved links, including unchanged rows omitted by a client."""

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        original = dict(self.get_queryset().values_list('pk', 'problem_id'))
        retained = original.copy()
        proposed = set()
        seen = set()
        for index, form in enumerate(self.forms):
            row = form.cleaned_data.get('id')
            if row is not None:
                if (index >= self.initial_form_count() or row.pk not in original or row.pk in seen
                        or row.pk != form.instance.pk or row.problem_id != original[row.pk]):
                    raise ValidationError(_('The contest problems changed. Reload the page and try again.'))
                seen.add(row.pk)
            deleted = self.can_delete and self._should_delete_form(form)
            problem = form.cleaned_data.get('problem')
            if row is not None and (deleted or problem is not None):
                retained.pop(row.pk)
            if deleted:
                continue
            if problem is not None:
                proposed.add(problem.pk)
        validate_contest_problems(self.instance, proposed.union(retained.values()), original)


class ProposeContestProblemFormSet(
        inlineformset_factory(
            Contest,
            ContestProblem,
            formset=ContestProblemFormSet,
            form=ProposeContestProblemForm,
            can_delete=True,
        )):
    def __init__(self, *args, **kwargs):
        org_pk = kwargs.pop('org_pk', None)
        contest = kwargs.get('instance')
        self.show_hidden_subtasks = contest is None or contest.pk is None
        form_kwargs = kwargs.pop('form_kwargs', {}).copy()
        form_kwargs['show_hidden_subtasks'] = self.show_hidden_subtasks
        if org_pk is not None:
            form_kwargs['org_pk'] = org_pk
        super(ProposeContestProblemFormSet, self).__init__(*args, form_kwargs=form_kwargs, **kwargs)

    def clean(self) -> None:
        """Checks that no Contest problems have the same order."""
        super(ProposeContestProblemFormSet, self).clean()
        if any(self.errors):
            # Don't bother validating the formset unless each form is valid on its own
            return
        orders = []
        for form in self.forms:
            if self.can_delete and self._should_delete_form(form):
                continue
            order = form.cleaned_data.get('order')
            if order and order in orders:
                raise ValidationError(_('Problems must have distinct order.'))
            orders.append(order)


class BlogPostForm(ModelForm):
    def __init__(self, *args, **kwargs):
        kwargs.pop('org_pk', None)
        super(BlogPostForm, self).__init__(*args, **kwargs)

    class Meta:
        model = BlogPost
        fields = ['title', 'publish_on', 'visible', 'content']
        widgets = {
            'content': MartorWidget(attrs={'data-markdownfy-url': reverse_lazy('blog_preview')}),
            'summary': MartorWidget(attrs={'data-markdownfy-url': reverse_lazy('blog_preview')}),
            'publish_on': DateTimeInput(format='%Y-%m-%d %H:%M:%S', attrs={'class': 'datetimefield'}),
        }


class ContestOptionHelp:
    def __init__(self, explanation, attrs=None):
        super().__init__(attrs)
        self.explanation = explanation

    def render(self, name, value, attrs=None, renderer=None):
        control = super().render(name, value, attrs, renderer)
        return format_html(
            '<div class="contest-option-control">{}'
            '<details class="contest-option-help"><summary aria-label="{}">i</summary><span>{}</span></details></div>',
            control, _('How this option works'), self.explanation,
        )


class ContestOptionCheckbox(ContestOptionHelp, forms.CheckboxInput):
    def render(self, name, value, attrs=None, renderer=None):
        # Distinguish an unchecked box from a request using an older form.
        return format_html(
            '<input type="hidden" name="{}" value="false">{}',
            name, super().render(name, value, attrs, renderer),
        )


class ContestOptionNumberInput(ContestOptionHelp, forms.NumberInput):
    pass


class ContestFormatSelect(forms.Select):
    def __init__(self, help_text, attrs=None, choices=()):
        super().__init__(attrs, choices)
        self.help_text = help_text

    def render(self, name, value, attrs=None, renderer=None):
        attrs = (attrs or {}).copy()
        help_id = None
        if attrs.get('id'):
            help_id = attrs['id'] + '_helptext'
            attrs['aria-describedby'] = ' '.join(filter(None, (attrs.get('aria-describedby'), help_id)))
        return mark_safe(get_template('widgets/contest_format_select.html').render({
            'select_widget': super().render(name, value, attrs, renderer),
            'help_text': self.help_text,
            'help_id': help_id,
        }))


class ContestFormatForm(ModelForm):
    vnoj_score_only = forms.BooleanField(
        label=_('Tie on equal scores'), required=False,
        widget=ContestOptionCheckbox(
            _('Contestants with the same total score share the same rank. Time and penalties are ignored.'),
            attrs={'data-vnoj-setting': 'score-only'},
        ),
    )
    vnoj_lso = forms.BooleanField(
        label=_('Last submission only'), required=False,
        widget=ContestOptionCheckbox(
            _('Use the latest time at which you first reached your best score on any problem. '
              'Leave this off to add those times across problems. Penalties still apply.'),
            attrs={'data-vnoj-setting': 'timed'},
        ),
    )
    vnoj_penalty = forms.IntegerField(
        label=_('Penalty (minutes)'), min_value=0, required=False,
        widget=ContestOptionNumberInput(
            _('Penalty minutes per counted submission before the first one that reaches your best score on a problem. '
              'Enter 0 to disable the penalty.'),
            attrs={'data-vnoj-setting': 'timed'},
        ),
    )
    vnoj_secondary_tiebreaker = forms.BooleanField(
        label=_('Secondary tiebreaker'), required=False,
        widget=ContestOptionCheckbox(
            _('If scores and times including penalties are tied, compare the latest time each contestant first '
              'reached their best score on any problem. The earlier time ranks higher, before penalties.'),
            attrs={'data-vnoj-setting': 'timed'},
        ),
    )
    timed_vnoj_fields = ('vnoj_lso', 'vnoj_penalty', 'vnoj_secondary_tiebreaker')

    class Media:
        css = {'all': ('contest-format-settings.css',)}
        js = ('contest-format-settings.js',)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.original_format_config = self.instance.format_config
        if self.instance.pk and (self.instance.offline_mode or self.instance.has_hidden_subtasks) and \
                self.instance.problems.filter(is_public=True).exists():
            for name in ('offline_mode', 'has_hidden_subtasks'):
                if name in self.fields and getattr(self.instance, name):
                    self.fields[name].help_text = _(
                        'This option is saved but inactive while the contest has public problems. '
                        'Removing the last public problem will reactivate it unless you turn it off.')
        if 'format_name' in self.fields:
            format_field = self.fields['format_name']
            format_field.widget = ContestFormatSelect(
                format_field.help_text, attrs=format_field.widget.attrs, choices=format_field.choices,
            )
            format_field.help_text = ''
        if 'vnoj_penalty' not in self.fields:
            return
        if 'format_config' in self.fields:
            config_field = self.fields['format_config']
            config_field.help_text = format_lazy(
                '{} {}', config_field.help_text,
                _('For ClueOJ, edit the ranking settings using the dedicated fields above.'),
            )

        previous_format = self.instance.format_name
        previous_config = self.original_format_config
        if previous_format != 'vnoj' or not isinstance(previous_config, dict):
            previous_config = {}
        defaults = VNOJContestFormat.config_defaults
        penalty = previous_config.get('penalty', defaults['penalty'])
        self.initial['vnoj_penalty'] = (
            int(penalty) if isinstance(penalty, int) and penalty >= 0 else defaults['penalty']
        )
        self.initial['vnoj_lso'] = previous_format == 'vnoj' and previous_config.get('LSO') is True
        self.initial['vnoj_score_only'] = previous_format == 'vnoj' and previous_config.get('score_only') is True
        self.initial['vnoj_secondary_tiebreaker'] = previous_config.get(
            'secondary_tiebreaker', defaults['secondary_tiebreaker'],
        ) is True

        if self.is_bound:
            is_vnoj = self.data.get(self.add_prefix('format_name')) == 'vnoj'
            score_only_field = self.fields['vnoj_score_only']
            score_only_field.disabled = not is_vnoj
            score_only_name = self.add_prefix('vnoj_score_only')
            score_only = self.initial['vnoj_score_only']
            if score_only_name in self.data:
                score_only = score_only_field.widget.value_from_datadict(self.data, self.files, score_only_name)
            for field_name in self.timed_vnoj_fields:
                self.fields[field_name].disabled = not is_vnoj or score_only

    @property
    def format_config_changed(self):
        return self.instance.format_config != self.original_format_config

    def clean(self):
        cleaned_data = super().clean()
        format_name = cleaned_data.get('format_name')
        has_json_field = 'format_config' in self.fields
        if format_name != 'vnoj':
            if format_name and self.instance.format_name == 'vnoj' and not has_json_field:
                self.instance.format_config = None
            return cleaned_data

        config = self.original_format_config
        if has_json_field:
            if 'format_config' not in cleaned_data:
                return cleaned_data
            posted_config = cleaned_data['format_config']
            if json.dumps(posted_config, sort_keys=True) != json.dumps(config, sort_keys=True):
                self.add_error('format_config', ValidationError(
                    _('You cannot edit JSON directly for ClueOJ. Use the ranking fields above.'),
                    code='clueoj_json_read_only',
                ))
                return cleaned_data

        if not {'vnoj_score_only', *self.timed_vnoj_fields}.issubset(cleaned_data):
            return cleaned_data

        if self.instance.format_name != 'vnoj':
            config = None
        if config is not None and not isinstance(config, dict):
            return cleaned_data

        penalty = cleaned_data['vnoj_penalty']
        lso = cleaned_data['vnoj_lso']
        if self.add_prefix('vnoj_penalty') not in self.data and self.add_prefix('vnoj_lso') not in self.data:
            lso = self.initial['vnoj_lso']
        score_only = (
            cleaned_data['vnoj_score_only'] if self.add_prefix('vnoj_score_only') in self.data
            else self.initial['vnoj_score_only']
        )
        secondary_tiebreaker = (
            cleaned_data['vnoj_secondary_tiebreaker'] if self.add_prefix('vnoj_secondary_tiebreaker') in self.data
            else self.initial['vnoj_secondary_tiebreaker']
        )
        config = {
            **(config or {}),
            'penalty': self.initial['vnoj_penalty'] if penalty is None else penalty,
            'LSO': lso,
            'score_only': score_only,
            'secondary_tiebreaker': secondary_tiebreaker,
        }
        self.instance.format_config = config
        if has_json_field:
            cleaned_data['format_config'] = config
        return cleaned_data


class ContestForm(ContestFormatForm):
    required_css_class = 'required'

    def __init__(self, *args, **kwargs):
        self.org_pk = org_pk = kwargs.pop('org_pk', None)
        self.user = kwargs.pop('user', None)
        super(ContestForm, self).__init__(*args, **kwargs)
        if self.instance.pk is not None:
            self.fields.pop('has_hidden_subtasks', None)
            if self.instance.has_hidden_subtasks:
                self.fields['disable_hidden_subtasks'] = BooleanField(
                    required=False, label=_('Turn off hidden subtasks'),
                    help_text=_('Hidden subtasks are currently configured. They only take effect when '
                                'the contest has no public problems.'),
                )

        # cannot use fields[].widget = ...
        # because it will remove the old values
        # just update the data url is fine
        if org_pk:
            self.fields['private_contestants'].widget.data_view = None
            self.fields['private_contestants'].widget.data_url = reverse('organization_profile_select2',
                                                                         args=(org_pk, ))

        self.fields['private_contestants'].help_text = \
            str(self.fields['private_contestants'].help_text) + ' ' + \
            str(_('You can paste a list of usernames into this box.'))

    def clean(self):
        cleaned_data = super().clean()
        if (self.instance.pk and not self.instance.has_hidden_subtasks and
                BooleanField(required=False).clean(self.data.get(self.add_prefix('has_hidden_subtasks')))):
            self.add_error(None, _('Hidden subtasks cannot be enabled on this edit page.'))
        if cleaned_data.get('disable_hidden_subtasks'):
            self.instance.has_hidden_subtasks = False
        start_time = cleaned_data.get('start_time')
        end_time = cleaned_data.get('end_time')

        if self.instance.pk:
            try:
                validate_organization_contest_duration(
                    start_time, end_time, self.instance.organizations.all(),
                    previous_duration=self.instance.contest_window_length,
                )
            except OrganizationContestDurationError as exc:
                self.add_error('end_time', exc)
                return cleaned_data

        has_long_perm = self.user and self.user.has_perm('judge.long_contest_duration')
        if end_time and start_time and \
           (end_time - start_time).days > settings.VNOJ_CONTEST_DURATION_LIMIT and not has_long_perm:
            raise forms.ValidationError(_('Contest duration cannot be longer than %d days')
                                        % settings.VNOJ_CONTEST_DURATION_LIMIT,
                                        'contest_duration_too_long')
        return cleaned_data

    def clean_key(self):
        key = self.cleaned_data['key']
        if self.org_pk is None:
            return key
        org = Organization.objects.get(pk=self.org_pk)
        prefix = get_organization_code_prefix(org.slug)
        if (not has_organization_code_prefix(key, org.slug) and (not self.user.is_superuser)):
            raise forms.ValidationError(_('Contest id must starts with `%s`') % (prefix, ),
                                        'contest_id_invalid_prefix')
        return key

    class Meta:
        model = Contest
        fields = [
            'key', 'name',
            'testing_start_time', 'start_time', 'end_time', 'time_limit', 'is_visible',
            'use_clarifications',
            'push_announcements',
            'disallow_virtual',
            'hide_problem_tags',
            'show_short_display',
            'has_hidden_subtasks',
            'offline_mode',
            'scoreboard_visibility',
            'format_name',
            'vnoj_score_only',
            'vnoj_lso',
            'vnoj_penalty',
            'vnoj_secondary_tiebreaker',
            'frozen_last_minutes',
            'description',
            'access_code',
            'is_private',
            'private_contestants',
        ]

        widgets = {
            'testing_start_time': DateTimeInput(format='%Y-%m-%d %H:%M:%S', attrs={'class': 'datetimefield'}),
            'start_time': DateTimeInput(format='%Y-%m-%d %H:%M:%S', attrs={'class': 'datetimefield'}),
            'end_time': DateTimeInput(format='%Y-%m-%d %H:%M:%S', attrs={'class': 'datetimefield'}),
            'description': MartorWidget(attrs={'data-markdownfy-url': reverse_lazy('contest_preview')}),
            'scoreboard_visibility': Select2Widget(),
            'private_contestants': HeavySelect2MultipleWidget(
                data_view='profile_select2',
                attrs={'style': 'width: 100%'},
            ),
        }
        help_texts = {
            'end_time': _('Users are able to pratice contest problems even if the contest has ended, '
                          "so don't set the contest time too high if you don't really need it."),
        }
        error_messages = {
            'key': {
                'invalid': _('Only accept alphanumeric characters (a-z, 0-9) and underscore (_)'),
            },
        }


class CompareSubmissionsForm(Form):
    user = forms.ChoiceField(
        widget=HeavySelect2MultipleWidget(data_view='profile_select2', attrs={'style': 'width: 100%'}),
    )
