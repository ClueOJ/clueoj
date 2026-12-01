from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('judge', '0272_organization_notifications'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='notificationdispatch',
            index=models.Index(fields=['organization', 'sender', 'created_at'], name='judge_notif_org_sender_day_idx'),
        ),
    ]
