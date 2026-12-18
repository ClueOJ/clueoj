from django.db import migrations, models


def convert_atcoder_contests(apps, schema_editor):
    Contest = apps.get_model('judge', 'Contest')
    contests = Contest.objects.using(schema_editor.connection.alias)
    converted = []
    for contest in contests.filter(format_name='atcoder'):
        config = {} if contest.format_config is None else contest.format_config
        if not isinstance(config, dict) or config.keys() - {'penalty'}:
            raise RuntimeError(f'Unsupported AtCoder configuration for contest {contest.key}.')
        penalty = config.get('penalty', 5)
        if not isinstance(penalty, int) or penalty < 0:
            raise RuntimeError(f'Invalid AtCoder penalty for contest {contest.key}.')

        contest.format_name = 'vnoj'
        contest.format_config = {
            'penalty': int(penalty),
            'LSO': True,
            'score_only': False,
            'secondary_tiebreaker': False,
        }
        # AtCoder does not apply the scoreboard freeze setting.
        contest.frozen_last_minutes = 0
        converted.append(contest)

    contests.bulk_update(converted, ['format_name', 'format_config', 'frozen_last_minutes'])


class Migration(migrations.Migration):
    dependencies = [('judge', '0286_rename_vnoj_contest_format')]

    operations = [
        # Rolling back the schema leaves the converted contests with equivalent ranking rules.
        migrations.RunPython(convert_atcoder_contests, migrations.RunPython.noop, atomic=True),
        migrations.AlterField(
            model_name='contest',
            name='format_name',
            field=models.CharField(
                choices=[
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
        migrations.AddConstraint(
            model_name='contest',
            constraint=models.CheckConstraint(
                check=~models.Q(format_name='atcoder'),
                name='contest_format_not_atcoder',
            ),
        ),
    ]
