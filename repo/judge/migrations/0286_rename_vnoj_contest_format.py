from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('judge', '0285_remove_voi_contest_format')]

    operations = [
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
                    ('vnoj', 'ClueOJ'),
                ],
                default='default',
                help_text='The contest format module to use.',
                max_length=32,
                verbose_name='contest format',
            ),
        ),
        migrations.AlterField(
            model_name='contest',
            name='frozen_last_minutes',
            field=models.IntegerField(
                default=0,
                help_text='If set, the scoreboard will be frozen for the last X minutes. '
                          'Only available for ICPC and ClueOJ format.',
                verbose_name='frozen last minutes',
            ),
        ),
    ]
