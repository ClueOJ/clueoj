from django.db import migrations
from django.db.models import Q


def remove_legacy_tag_data(apps, schema_editor):
    alias = schema_editor.connection.alias
    comments = apps.get_model('judge', 'Comment').objects.using(alias)
    tag_page = Q(page__startswith='t:')
    tag_comments = comments.filter(tag_page)

    if tag_comments.exists():
        tag_parent = Q(parent__page__startswith='t:')
        mixed_replies = comments.filter(parent_id__isnull=False).filter(
            (tag_page & ~tag_parent) | (~tag_page & tag_parent),
        )
        if mixed_replies.exists():
            # Deleting only part of a tree can cascade across pages or invalidate MPTT bounds.
            raise RuntimeError('Resolve replies between Tag Project and other pages before removing Tag Project.')
        tag_comments.delete()

    apps.get_model('judge', 'CommentLock').objects.using(alias).filter(tag_page).delete()

    # Keep the content types so existing admin logs and revision records are retained.
    apps.get_model('auth', 'Permission').objects.using(alias).filter(
        content_type__app_label='judge',
        content_type__model__in=('tag', 'tagdata', 'taggroup', 'tagproblem'),
    ).delete()


class Migration(migrations.Migration):
    dependencies = [
        ('judge', '0273_organization_notification_quota_index'),
    ]

    operations = [
        migrations.RunPython(remove_legacy_tag_data),
        migrations.RemoveField(model_name='tagproblem', name='tag'),
        migrations.DeleteModel(name='TagData'),
        migrations.DeleteModel(name='Tag'),
        migrations.DeleteModel(name='TagGroup'),
        migrations.DeleteModel(name='TagProblem'),
        migrations.RemoveField(model_name='profile', name='allow_tagging'),
    ]
