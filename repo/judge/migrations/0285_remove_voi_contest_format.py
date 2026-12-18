from django.db import migrations, models


def require_no_voi_contests(apps, schema_editor):
    Contest = apps.get_model('judge', 'Contest')
    if Contest.objects.using(schema_editor.connection.alias).filter(format_name='voi').exists():
        raise RuntimeError(
            'VOI contests still exist. Change their contest format before applying this migration.',
        )


class Migration(migrations.Migration):
    dependencies = [('judge', '0284_ordered_pinned_problems')]

    operations = [
        migrations.RunPython(require_no_voi_contests, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='contest',
            name='format_name',
            field=models.CharField(
                choices=[
                    ('atcoder', 'AtCoder'),
                    ('default', 'Default'),
                    ('ecoo', 'ECOO'),
                    ('icpc', 'ICPC'),
                    ('ioi', 'IOI (pre-2016)'),
                    ('ioi16', 'IOI'),
                    ('ultimate', 'Last Submission'),
                    ('vnoj', 'VNOJ'),
                ],
                default='default',
                help_text='The contest format module to use.',
                max_length=32,
                verbose_name='contest format',
            ),
        ),
        migrations.AddConstraint(
            model_name='contest',
            constraint=models.CheckConstraint(
                check=~models.Q(format_name='voi'),
                name='contest_format_not_voi',
            ),
        ),
    ]
