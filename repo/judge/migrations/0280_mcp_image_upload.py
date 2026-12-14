from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('judge', '0279_mcp_draft_metadata_actions')]

    operations = [
        migrations.AlterField(
            model_name='mcprequestlog',
            name='action',
            field=models.CharField(
                choices=[
                    ('create_draft', 'Create draft'),
                    ('read_draft', 'Read problem'),
                    ('read_taxonomy', 'List problem groups and types'),
                    ('update_draft', 'Update problem metadata'),
                    ('upload_image', 'Upload image'),
                    ('apply_tests', 'Apply test data'),
                    ('unlock_tests', 'Unlock test data'),
                    ('add_sources', 'Upload invocation sources'),
                    ('run_invocation', 'Run invocation'),
                    ('read_report', 'Read invocation report'),
                ],
                max_length=20,
                verbose_name='action',
            ),
        ),
    ]
