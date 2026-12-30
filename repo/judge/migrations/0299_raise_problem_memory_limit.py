from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import migrations, models


MAX_MEMORY_LIMIT = 1536 * 1024


class Migration(migrations.Migration):
    dependencies = [('judge', '0298_contest_recognized_testers')]

    operations = [
        migrations.AlterField(
            model_name='languagelimit',
            name='memory_limit',
            field=models.IntegerField(
                validators=[MinValueValidator(0), MaxValueValidator(MAX_MEMORY_LIMIT)],
                verbose_name='memory limit',
            ),
        ),
        migrations.AlterField(
            model_name='problem',
            name='memory_limit',
            field=models.PositiveIntegerField(
                help_text='The memory limit for this problem, in kilobytes (e.g. 64mb = 65536 kilobytes).',
                validators=[MinValueValidator(0), MaxValueValidator(MAX_MEMORY_LIMIT)],
                verbose_name='memory limit',
            ),
        ),
    ]
