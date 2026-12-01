from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('judge', '0266_notification_dispatch')]

    operations = [
        migrations.AddIndex(
            model_name='notification',
            index=models.Index(fields=['created_at'], name='judge_notif_expiry_idx'),
        ),
    ]
