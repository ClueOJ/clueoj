from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import migrations, models


MAX_MEMORY_LIMIT = 1048576


def cap_memory_limits(apps, schema_editor):
    database = schema_editor.connection.alias
    for model_name in ('Problem', 'LanguageLimit'):
        model = apps.get_model('judge', model_name)
        model.objects.using(database).filter(memory_limit__gt=MAX_MEMORY_LIMIT).update(memory_limit=MAX_MEMORY_LIMIT)


class Migration(migrations.Migration):
    dependencies = [
        ('judge', '0280_mcp_image_upload'),
    ]

    operations = [
        migrations.RunPython(cap_memory_limits, migrations.RunPython.noop),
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
