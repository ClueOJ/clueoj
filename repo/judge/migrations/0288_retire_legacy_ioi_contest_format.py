from django.db import migrations, models


def convert_legacy_ioi_contests(apps, schema_editor):
    Contest = apps.get_model('judge', 'Contest')
    contests = Contest.objects.using(schema_editor.connection.alias)
    converted = []
    for contest in contests.filter(format_name='ioi'):
        config = {} if contest.format_config is None else contest.format_config
        if (not isinstance(config, dict) or config.keys() - {'cumtime', 'last_score_altering'} or
                any(not isinstance(value, bool) for value in config.values())):
            raise RuntimeError(f'Unsupported IOI (pre-2016) configuration for contest {contest.key}.')

        cumtime = config.get('cumtime', False)
        last_score_altering = config.get('last_score_altering', False)
        contest.format_name = 'vnoj'
        contest.format_config = {
            'score_only': not (cumtime or last_score_altering),
            'LSO': last_score_altering and not cumtime,
            'penalty': 0,
            'secondary_tiebreaker': last_score_altering,
        }
        # IOI (pre-2016) ignored the scoreboard freeze setting.
        contest.frozen_last_minutes = 0
        converted.append(contest)

    contests.bulk_update(converted, ['format_name', 'format_config', 'frozen_last_minutes'], batch_size=100)


class Migration(migrations.Migration):
    dependencies = [('judge', '0287_retire_atcoder_contest_format')]

    operations = [
        # Converted contests keep their ClueOJ configuration if the schema is rolled back.
        migrations.RunPython(convert_legacy_ioi_contests, migrations.RunPython.noop, atomic=True),
        migrations.AlterField(
            model_name='contest',
            name='format_name',
            field=models.CharField(
                choices=[
                    ('default', 'Default'),
                    ('ecoo', 'ECOO'),
                    ('icpc', 'ICPC'),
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
                check=~models.Q(format_name='ioi'),
                name='contest_format_not_legacy_ioi',
            ),
        ),
    ]
