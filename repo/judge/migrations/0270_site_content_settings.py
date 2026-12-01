from django.db import migrations, models


WELCOME_TITLE = '👋 Chào mừng các bạn đến với ClueOJ!'
WELCOME_BODY = (
    '📌 Nếu đây là lần đầu các bạn tới trang web của chúng mình, các bạn có thể truy cập vào bài '
    '[A cộng B](/problem/contest06_aa) để làm quen với giao diện.\n\n'
    '📚 Bên cạnh bộ đề, chúng mình còn cung cấp *tính năng tổ chức* để cho các bạn, thầy cô tiện lợi hơn '
    'trong việc giảng dạy như đăng tải bài tập, tạo kỳ thi của riêng mình và tận dụng các tính năng nâng cao của '
    'ClueOJ. Thông tin chi tiết có thể xem tại [*Đăng ký tổ chức*](/shop/).\n\n'
    '👀 Hiện tại, chúng mình đang hướng tới một OJ vì cộng đồng. Nếu các bạn có đề thi của các kỳ thi trong nước '
    'nào mà chúng mình chưa có, các bạn có thể đóng góp tại phần [*Thư viện đề thi*](/exams-list/) để chúng mình '
    'cân nhắc đăng tải. Mọi đóng góp từ cộng đồng sẽ được đăng tải công khai và phi lợi nhuận.'
)


class Migration(migrations.Migration):
    dependencies = [('judge', '0269_exam_contribution_settings')]

    operations = [
        migrations.RenameModel(old_name='ExamContributionSettings', new_name='SiteContentSettings'),
        migrations.RenameField(model_name='sitecontentsettings', old_name='url', new_name='exam_contribution_url'),
        migrations.AlterModelOptions(
            name='sitecontentsettings',
            options={'verbose_name': 'Site content and links', 'verbose_name_plural': 'Site content and links'},
        ),
        migrations.AddField(
            model_name='sitecontentsettings',
            name='welcome_title',
            field=models.CharField(default=WELCOME_TITLE, max_length=200, verbose_name='welcome title'),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name='sitecontentsettings',
            name='welcome_body',
            field=models.TextField(default=WELCOME_BODY, max_length=10000, verbose_name='welcome content'),
            preserve_default=False,
        ),
        migrations.RemoveConstraint(model_name='sitecontentsettings', name='exam_contribution_settings_singleton'),
        migrations.AddConstraint(
            model_name='sitecontentsettings',
            constraint=models.CheckConstraint(check=models.Q(id=1), name='site_content_settings_singleton'),
        ),
    ]
