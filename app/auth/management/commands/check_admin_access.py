"""R6 升级前检查：至少保留一名可创建教师的 Django 管理员。"""
from django.core.management.base import BaseCommand, CommandError

from app.auth.permissions import can_manage_teachers
from app.db.models import User


class Command(BaseCommand):
    help = "检查是否存在启用中的 staff 管理员且具备 db.add_user 权限"

    def handle(self, *args, **options):
        admins = [
            user.username
            for user in User.objects.defer("must_change_password").filter(is_active=True).order_by("username")
            if user.password and user.has_usable_password() and can_manage_teachers(user)
        ]
        if not admins:
            raise CommandError(
                "未找到已设置可用密码的管理员。请先运行 python manage.py createsuperuser 创建管理员，"
                "并确认该账号启用、is_staff=True 且具有 db.add_user 权限；"
                "不要在未确认管理员可用前升级。"
            )
        self.stdout.write(
            self.style.SUCCESS(
                f"管理员权限预检通过（不验证实际口令），共 {len(admins)} 个：{', '.join(admins)}。"
            )
        )
