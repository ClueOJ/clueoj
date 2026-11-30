from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('judge', '0263_conservative_visibility')]

    operations = [
        migrations.AlterField(
            model_name='problem', name='is_locked',
            field=models.BooleanField(default=False, editable=False, verbose_name='test data locked'),
        ),
    ]
