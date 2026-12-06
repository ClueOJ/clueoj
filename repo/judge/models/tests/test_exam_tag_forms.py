from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import TestCase

from judge.admin.exam import ExamTagAdminForm
from judge.forms import ProblemImportPolygonForm


class ExamTagYearChoiceTests(TestCase):
    @patch('django.utils.timezone.now', return_value=datetime(2026, 12, 6, tzinfo=timezone.utc))
    def test_creation_forms_accept_next_year(self, _now):
        admin_form = ExamTagAdminForm()
        polygon_form = ProblemImportPolygonForm(user=SimpleNamespace(is_superuser=True))

        for form, field_name in ((admin_form, 'year'), (polygon_form, 'new_exam_tag_year')):
            with self.subTest(form=type(form).__name__):
                field = form.fields[field_name]
                self.assertEqual(list(field.choices)[:3], [('', '---------'), (2027, '2027'), (2026, '2026')])
                self.assertEqual(field.clean('2027'), 2027)
                self.assertEqual(field.clean('2026'), 2026)
                self.assertIsNone(field.clean(''))
                with self.assertRaises(ValidationError):
                    field.clean('2028')
