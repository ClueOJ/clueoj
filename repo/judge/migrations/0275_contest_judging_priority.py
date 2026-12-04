from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ('judge', '0274_remove_legacy_tag_project'),
    ]

    operations = [
        migrations.CreateModel(
            name='ContestJudgingPriority',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('contest', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE,
                                                related_name='judging_priority', to='judge.contest')),
            ],
        ),
    ]
