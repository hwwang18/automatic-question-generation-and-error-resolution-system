from django.core.exceptions import ValidationError


class ReservedPasswordValidator:
    def validate(self, password, user=None):
        value = password.strip().casefold()
        if (not value or value == "demo1234!" or value.startswith(
                ("replace", "change-me", "changeme", "placeholder", "your-password"))):
            raise ValidationError(self.get_help_text(), code="reserved_password")

    def get_help_text(self):
        return "不能使用空白、演示或模板口令。"
