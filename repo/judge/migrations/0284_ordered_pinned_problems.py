from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import migrations, models
from django.db.models import CASCADE


class Migration(migrations.Migration):
    dependencies = [('judge', '0283_organization_slug_changed_at')]

    operations = [
        migrations.CreateModel(
            name='PinnedProblem',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('position', models.PositiveSmallIntegerField(
                    help_text='Smaller numbers appear first.',
                    validators=[MinValueValidator(1), MaxValueValidator(50)],
                    verbose_name='Order',
                )),
                ('problem', models.ForeignKey(
                    on_delete=CASCADE, related_name='+', to='judge.problem', verbose_name='problem',
                )),
                ('site_content_settings', models.ForeignKey(
                    on_delete=CASCADE, related_name='problem_pins', to='judge.sitecontentsettings',
                )),
            ],
            options={
                'verbose_name': 'Pinned problem',
                'verbose_name_plural': 'Pinned problems',
                'ordering': ('position',),
            },
        ),
        migrations.AddConstraint(
            model_name='pinnedproblem',
            constraint=models.UniqueConstraint(
                fields=('site_content_settings', 'problem'), name='site_pin_unique_problem',
            ),
        ),
        migrations.AddConstraint(
            model_name='pinnedproblem',
            constraint=models.UniqueConstraint(
                fields=('site_content_settings', 'position'), name='site_pin_unique_position',
            ),
        ),
        migrations.AddConstraint(
            model_name='pinnedproblem',
            constraint=models.CheckConstraint(
                check=models.Q(position__gte=1, position__lte=50), name='site_pin_position_range',
            ),
        ),
    ]
