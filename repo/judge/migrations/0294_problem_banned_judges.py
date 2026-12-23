from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('judge', '0293_streak_dispatch_best'),
    ]

    operations = [
        migrations.AddField(
            model_name='problem',
            name='banned_judges',
            field=models.ManyToManyField(
                blank=True, related_name='banned_problems', to='judge.Judge', verbose_name='Banned judges',
                help_text='These judges cannot grade this problem or its mirrors. '
                          'Mirrors inherit the root problem’s list.',
            ),
        ),
    ]
