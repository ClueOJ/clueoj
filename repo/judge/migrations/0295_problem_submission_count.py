from django.db import migrations, models
from django.db.models import Count


def populate_submission_counts(apps, schema_editor):
    db = schema_editor.connection.alias
    problems = apps.get_model('judge', 'Problem').objects.using(db)
    submissions = apps.get_model('judge', 'Submission').objects.using(db)
    counts = list(submissions.filter(user__is_unlisted=False, offline_hidden=False)
                  .order_by().values('problem_id').annotate(total=Count('pk')).values_list('problem_id', 'total'))
    batch_size = 500
    for start in range(0, len(counts), batch_size):
        problems.bulk_update([
            problems.model(pk=pk, submission_count=total) for pk, total in counts[start:start + batch_size]
        ], ['submission_count'], batch_size=batch_size)


class Migration(migrations.Migration):
    dependencies = [
        ('judge', '0294_problem_banned_judges'),
    ]

    operations = [
        migrations.AddField(
            model_name='problem',
            name='submission_count',
            field=models.PositiveIntegerField(default=0, editable=False),
        ),
        migrations.RunPython(populate_submission_counts, migrations.RunPython.noop),
    ]
