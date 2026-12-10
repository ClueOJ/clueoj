from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('judge', '0275_contest_judging_priority'),
    ]

    operations = [
        migrations.AddField(
            model_name='judge',
            name='supports_remote_data',
            field=models.BooleanField(default=False, editable=False),
        ),
    ]
