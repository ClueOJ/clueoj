import csv
import io
import secrets
from collections import Counter
from dataclasses import dataclass, field

from django import forms
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.http import HttpResponse
from django.shortcuts import render
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods

from judge.models import Language, Organization, Profile
from judge.views.register import CustomRegistrationForm

CSV_COLUMNS = ('username', 'fullname', 'password', 'overridenames', 'org')
SAMPLE_ROWS = (
    ('hocsinh01', 'Nguyễn Minh An', '', 'Minh An', 'lop-10a|doi-tuyen'),
    ('hocsinh02', 'Trần Gia Bảo', '123', '', 'lop-10a'),
)
MAX_UPLOAD_BYTES = 2 * 1024 * 1024
MAX_ROWS = 1000


class ImportUsersForm(forms.Form):
    csv_file = forms.FileField(label='Tệp CSV', widget=forms.ClearableFileInput(attrs={'accept': '.csv,text/csv'}))


@dataclass
class AccountRow:
    line: int
    username: str
    org_slugs: tuple
    values: dict = field(repr=False)


@sensitive_variables()
def _parse_csv(upload):
    if upload.size > MAX_UPLOAD_BYTES:
        raise ValidationError('Tệp CSV vượt quá giới hạn 2 MiB.')
    try:
        content = upload.read().decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        raise ValidationError('Tệp CSV phải dùng mã hóa UTF-8.') from exc

    reader = csv.reader(io.StringIO(content, newline=''), strict=True)
    username_field = CustomRegistrationForm.base_fields['username']
    fullname_limit = User._meta.get_field('first_name').max_length
    override_limit = Profile._meta.get_field('username_display_override').max_length
    rows, errors, seen = [], [], {}
    row_count = 0
    try:
        columns = next(reader, [])
        if len(columns) != len(CSV_COLUMNS) or set(columns) != set(CSV_COLUMNS):
            raise ValidationError('Dòng 1 phải có đủ năm cột: %s.' % ', '.join(CSV_COLUMNS))

        while True:
            line = reader.line_num + 1
            cells = next(reader, None)
            if cells is None:
                break
            if not cells:
                continue
            row_count += 1
            if row_count > MAX_ROWS:
                raise ValidationError('Mỗi tệp CSV tối đa %d tài khoản.' % MAX_ROWS)
            if len(cells) != len(columns):
                errors.append('Dòng %d: cần đúng năm ô.' % line)
                continue
            if any('\x00' in cell for cell in cells):
                errors.append('Dòng %d: chứa ký tự NUL không hợp lệ.' % line)
                continue

            values = dict(zip(columns, cells))
            try:
                username = username_field.clean(values['username'])
            except ValidationError:
                errors.append('Dòng %d: username phải có từ 1 đến %d chữ cái ASCII, chữ số hoặc dấu gạch dưới.' % (
                    line, username_field.max_length,
                ))
                continue
            normalized = username.lower()
            if normalized in seen:
                errors.append('Dòng %d: username %s trùng với dòng %d.' % (line, username, seen[normalized]))
            else:
                seen[normalized] = line
            if len(values['fullname']) > fullname_limit:
                errors.append('Dòng %d: fullname vượt quá %d ký tự.' % (line, fullname_limit))
            if len(values['overridenames']) > override_limit:
                errors.append('Dòng %d: overridenames vượt quá %d ký tự.' % (line, override_limit))
            org_value = values['org'].strip()
            org_slugs = tuple(dict.fromkeys(slug.strip() for slug in org_value.split('|'))) if org_value else ()
            if '' in org_slugs:
                errors.append('Dòng %d: thiếu slug tổ chức cạnh dấu phân cách |.' % line)
            rows.append(AccountRow(line, username, org_slugs, values))
    except csv.Error as exc:
        raise ValidationError('CSV không hợp lệ tại dòng %d.' % reader.line_num) from exc

    if errors:
        raise ValidationError(errors)
    if not rows:
        raise ValidationError('Tệp CSV cần ít nhất một tài khoản.')
    return columns, rows


def _existing_username_errors(rows):
    # Let the database compare usernames using the same collation as its unique constraint.
    if not User.objects.filter(username__in=[row.username for row in rows]).exists():
        return []
    return ['Dòng %d: username %s đã tồn tại.' % (row.line, row.username)
            for row in rows if User.objects.filter(username=row.username).exists()]


def _validate_database(rows, *, lock_organizations=False):
    counts = Counter(slug for row in rows for slug in row.org_slugs)
    queryset = Organization.objects.filter(slug__in=counts).order_by('pk')
    if lock_organizations:
        queryset = queryset.select_for_update()
    organizations = {org.slug: org for org in queryset}
    errors = _existing_username_errors(rows)
    for row in rows:
        for slug in row.org_slugs:
            if slug not in organizations:
                errors.append('Dòng %d: không tìm thấy tổ chức có slug %s.' % (row.line, slug))
    for slug, org in organizations.items():
        limit = org.get_member_limit()
        if limit is not None and org.members.count() + counts[slug] > limit:
            lines = ', '.join(str(row.line) for row in rows if slug in row.org_slugs)
            errors.append('Dòng %s: tổ chức %s không đủ chỗ cho %d tài khoản.' % (lines, slug, counts[slug]))
    if errors:
        raise ValidationError(errors)
    return organizations


@sensitive_variables()
def _prepare_accounts(rows):
    accounts = []
    for row in rows:
        password = row.values['password'] or secrets.token_urlsafe(15)
        user = User(username=row.username, first_name=row.values['fullname'], is_active=True)
        user.set_password(password)
        row.values['password'] = password
        accounts.append((row, user))
    return accounts


@sensitive_variables()
@transaction.atomic
def _save_accounts(rows, accounts):
    organizations = _validate_database(rows, lock_organizations=True)
    language = Language.get_default_language()
    for row, user in sorted(accounts, key=lambda account: account[0].username.lower()):
        user.save()
        profile = Profile.objects.create(user=user, language=language,
                                         username_display_override=row.values['overridenames'])
        if row.org_slugs:
            profile.organizations.add(*(organizations[slug] for slug in row.org_slugs))


@sensitive_variables()
def _csv_attachment(filename, columns, rows):
    output = io.StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow(columns)
    writer.writerows(rows)
    response = HttpResponse(output.getvalue().encode('utf-8-sig'), content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="%s"' % filename
    return response


@sensitive_variables()
def _import_csv(upload):
    columns, rows = _parse_csv(upload)
    _validate_database(rows)
    accounts = _prepare_accounts(rows)
    result = _csv_attachment('import-users-result.csv', columns,
                             ([row.values[column] for column in columns] for row in rows))
    try:
        _save_accounts(rows, accounts)
    except IntegrityError as exc:
        errors = _existing_username_errors(rows)
        if not errors:
            raise
        raise ValidationError(errors) from exc
    except OperationalError as exc:
        if not exc.args or exc.args[0] not in (1205, 1213):
            raise
        errors = _existing_username_errors(rows)
        raise ValidationError(errors or ['Dữ liệu vừa thay đổi. Hãy thử import lại.']) from exc
    return result


@never_cache
@login_required
@require_http_methods(['GET', 'POST'])
@sensitive_post_parameters()
@sensitive_variables()
@csrf_protect
def index(request):
    if not request.user.is_active or not request.user.is_superuser:
        raise PermissionDenied

    if request.method == 'GET' and request.GET.get('sample') == '1':
        return _csv_attachment('import-users-sample.csv', CSV_COLUMNS, SAMPLE_ROWS)

    form = ImportUsersForm(request.POST, request.FILES) if request.method == 'POST' else ImportUsersForm()
    if form.is_bound and form.is_valid():
        try:
            return _import_csv(form.cleaned_data['csv_file'])
        except ValidationError as exc:
            form.add_error('csv_file', exc)

    return render(request, 'import-users.html', {
        'title': _('Tools'),
        'form': form,
        'max_rows': MAX_ROWS,
        'ignore_user_script': True,
    }, status=400 if form.is_bound else 200)
