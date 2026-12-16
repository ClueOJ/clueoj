from django.core.validators import RegexValidator
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('judge', '0282_remove_problem_show_statement')]

    operations = [
        migrations.AddField(
            model_name='organization',
            name='slug_changed_at',
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        *[
            migrations.AlterField(
                model_name=model_name,
                name='page',
                field=models.CharField(
                    db_index=True,
                    max_length=34,
                    validators=[RegexValidator(r'^\w+:[a-z0-9A-Z_]+$', r'Page code must be ^\w+:[a-z0-9A-Z_]+$')],
                    verbose_name='associated page',
                ),
            )
            for model_name in ('comment', 'commentlock')
        ],
    ]
