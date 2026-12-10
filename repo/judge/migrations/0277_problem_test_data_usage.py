import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('judge', '0276_judge_supports_remote_data'),
    ]

    operations = [
        migrations.CreateModel(
            name='ProblemTestDataUsage',
            fields=[
                ('problem', models.OneToOneField(
                    on_delete=django.db.models.deletion.CASCADE, primary_key=True,
                    related_name='test_data_usage', serialize=False, to='judge.problem',
                )),
                ('size_bytes', models.PositiveBigIntegerField()),
            ],
        ),
        migrations.RemoveField(model_name='problem', name='storage_owner_organization'),
    ]
