from django.db import migrations, models


def copy_tester_credits(apps, schema_editor):
    contest = apps.get_model('judge', 'Contest')
    db = schema_editor.connection.alias
    testers = contest.testers.through.objects.using(db).values('contest_id', 'profile_id')
    credit = contest.recognized_testers.through
    credit.objects.using(db).bulk_create([credit(**pair) for pair in testers], batch_size=500)


class Migration(migrations.Migration):
    dependencies = [('judge', '0297_contest_testing_start_time')]

    operations = [
        migrations.AddField(
            model_name='contest',
            name='recognized_testers',
            field=models.ManyToManyField(
                blank=True, related_name='+', to='judge.profile', verbose_name='recognized testers',
                help_text='These users are thanked in the contest summary when author names are visible. '
                          'This list does not affect access or participation.',
            ),
        ),
        migrations.RunPython(copy_tester_credits, migrations.RunPython.noop),
    ]
