from django.db import migrations, models


class AddSubmissionListIndexes(migrations.SeparateDatabaseAndState):
    # Django 3.2 omits DESC on MariaDB, including versions that support it.
    mariadb_sql = migrations.RunSQL(
        sql=(
            'ALTER TABLE `judge_submission` '
            'ADD INDEX IF NOT EXISTS `judge_sub_problem_id_desc_idx` (`problem_id`, `id` DESC), '
            'ADD INDEX IF NOT EXISTS `judge_sub_contest_id_desc_idx` (`contest_object_id`, `id` DESC), '
            'ALGORITHM=INPLACE, LOCK=NONE'
        ),
        reverse_sql=(
            'ALTER TABLE `judge_submission` '
            'DROP INDEX IF EXISTS `judge_sub_problem_id_desc_idx`, '
            'DROP INDEX IF EXISTS `judge_sub_contest_id_desc_idx`, '
            'ALGORITHM=INPLACE, LOCK=NONE'
        ),
        hints={'model_name': 'submission'},
    )

    def _database_operation(self, schema_editor):
        connection = schema_editor.connection
        if connection.vendor == 'mysql' and connection.mysql_is_mariadb and connection.mysql_version >= (10, 8):
            return self.mariadb_sql
        return migrations.SeparateDatabaseAndState(database_operations=self.state_operations)

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        self._database_operation(schema_editor).database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        self._database_operation(schema_editor).database_backwards(app_label, schema_editor, from_state, to_state)

    def describe(self):
        return 'Create indexes for problem and contest submission lists'


class Migration(migrations.Migration):
    dependencies = [
        ('judge', '0289_default_contest_format_clueoj'),
    ]

    operations = [
        AddSubmissionListIndexes(state_operations=[
            migrations.AddIndex(
                model_name='submission',
                index=models.Index(fields=['problem', '-id'], name='judge_sub_problem_id_desc_idx'),
            ),
            migrations.AddIndex(
                model_name='submission',
                index=models.Index(fields=['contest_object', '-id'], name='judge_sub_contest_id_desc_idx'),
            ),
        ]),
    ]
