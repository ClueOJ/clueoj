from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('judge', '0270_site_content_settings')]

    operations = [
        migrations.AddField(
            model_name='sitecontentsettings',
            name='welcome_enabled',
            field=models.BooleanField(default=True, verbose_name='Show welcome box'),
        ),
    ]
