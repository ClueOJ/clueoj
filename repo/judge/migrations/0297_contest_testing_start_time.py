from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('judge', '0296_contest_export')]

    operations = [
        migrations.AddField(
            model_name='contest', name='testing_start_time',
            field=models.DateTimeField(
                'testing starts', null=True, blank=True,
                help_text='Optional. Until the start time, only private contestants can compete. '
                          'Leave the private checkbox unchecked to open the contest at the start time. '
                          'Early submissions count at 00:00:00.',
            ),
        ),
    ]
