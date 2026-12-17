from django.test import SimpleTestCase
from django.utils.translation import override

from judge.jinja2.submission import submission_score


class SubmissionScoreTests(SimpleTestCase):
    def test_rounded_integer_has_no_decimal_separator(self):
        for language in ('en', 'vi'):
            with self.subTest(language=language), override(language):
                self.assertEqual(submission_score(99.99999999999999), '100')
                self.assertEqual(submission_score(100), '100')

    def test_fractional_score_keeps_localized_precision(self):
        for language, expected in (('en', '99.999'), ('vi', '99,999')):
            with self.subTest(language=language), override(language):
                self.assertEqual(submission_score(99.9994), expected)
