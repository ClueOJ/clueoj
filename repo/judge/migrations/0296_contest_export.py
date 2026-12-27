from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('judge', '0295_problem_submission_count')]

    operations = [
        migrations.AddField(
            model_name='sitecontentsettings', name='export_enabled',
            field=models.BooleanField('Bật gửi dữ liệu contest', default=False),
        ),
        migrations.AddField(
            model_name='sitecontentsettings', name='export_contest',
            field=models.ForeignKey('judge.Contest', verbose_name='Contest', null=True, blank=True,
                                    related_name='+', on_delete=models.SET_NULL),
        ),
        migrations.AddField(
            model_name='sitecontentsettings', name='export_destinations',
            field=models.JSONField('Đích nhận', default=dict, blank=True),
        ),
    ]
