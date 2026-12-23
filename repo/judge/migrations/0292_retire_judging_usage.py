from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [('judge', '0291_merge_submission_indexes_and_mcp')]

    # Keep the table, index and data available for reconciliation and rollback.
    # Both directions change Django's model state only.
    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[migrations.DeleteModel(name='JudgingUsageDaily')],
        ),
    ]
