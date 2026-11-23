from django import forms
from django.template.loader import get_template
from django.utils.safestring import mark_safe


class StatementFileInput(forms.FileInput):
    pdf_url = None

    def render(self, name, value, attrs=None, renderer=None):
        original = super().render(name, value, attrs, renderer)
        if not self.pdf_url:
            return original
        return mark_safe(get_template('widgets/statement_file.html').render({
            'original_widget': original,
            'pdf_url': self.pdf_url,
        }))
