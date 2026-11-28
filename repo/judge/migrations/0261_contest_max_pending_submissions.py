from django.core.validators import MinValueValidator
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('judge', '0260_problem_data_manifest')]

    operations = [
        migrations.AddField(
            model_name='contest',
            name='max_pending_submissions',
            field=models.PositiveIntegerField(
                blank=True, default=None, null=True, validators=[MinValueValidator(1)],
                verbose_name='maximum pending submissions per user',
                help_text='Maximum number of unfinished submissions per user, including queued and grading submissions. '
                          'Leave blank to use the site limit. Enter a positive integer, such as 99 or 999, for a higher limit.',
            ),
        ),
        migrations.AddConstraint(
            model_name='contest',
            constraint=models.CheckConstraint(
                check=models.Q(max_pending_submissions__isnull=True) | models.Q(max_pending_submissions__gte=1),
                name='contest_pending_limit_positive',
            ),
        ),
    ]
