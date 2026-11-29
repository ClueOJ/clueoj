from django.db import migrations, models


def hide_own_only_rankings(apps, schema_editor):
    Contest = apps.get_model('judge', 'Contest')
    Contest.objects.using(schema_editor.connection.alias).filter(conservative_visibility=2).update(
        conservative_visibility=0,
    )


class Migration(migrations.Migration):
    dependencies = [('judge', '0262_merge_empty_tests_contest_pending')]

    operations = [
        migrations.RenameField('contest', 'show_conservative_ranking', 'conservative_visibility'),
        migrations.AlterField('contest', 'conservative_visibility', models.PositiveSmallIntegerField(
            choices=[(0, 'No'), (2, 'Only me'), (1, 'Yes')], default=1, editable=False,
        )),
        migrations.RunPython(migrations.RunPython.noop, hide_own_only_rankings),
    ]
