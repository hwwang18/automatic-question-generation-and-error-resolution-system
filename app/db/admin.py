"""R6 管理后台入口：账号授权与只读审计。"""
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.forms import AdminPasswordChangeForm, UserCreationForm as BaseUserCreationForm

from app.db.models import ClassInvitation, ManagementAudit, User


class AccountCreationForm(BaseUserCreationForm):
    class Meta(BaseUserCreationForm.Meta):
        model = User
        fields = ("username", "display_name", "role")


class ResetPasswordForm(AdminPasswordChangeForm):
    def save(self, commit=True):
        if self.user.is_student and not self.user.is_staff:
            self.user.must_change_password = True
        return super().save(commit=commit)


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    change_password_form = ResetPasswordForm
    add_form = AccountCreationForm
    fieldsets = (
        (None, {"fields": ("username", "password")}),
        ("账号信息", {"fields": ("display_name", "role", "email", "first_name", "last_name")}),
        (
            "权限",
            {
                "fields": (
                    "is_active",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                )
            },
        ),
        ("重要日期", {"fields": ("last_login", "date_joined")}),
    )
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": (
                    "username",
                    "display_name",
                    "role",
                    "password1",
                    "password2",
                ),
            },
        ),
    )
    list_display = (
        "username",
        "display_name",
        "role",
        "is_staff",
        "is_superuser",
        "is_active",
    )
    list_filter = ("role", "is_staff", "is_superuser", "is_active")
    search_fields = ("username", "display_name", "email")
    filter_horizontal = ("groups", "user_permissions")


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ClassInvitation)
class ClassInvitationAdmin(ReadOnlyAdmin):
    list_display = (
        "invitation_id",
        "classroom",
        "student",
        "status",
        "invited_by",
        "created_at",
        "responded_at",
    )
    list_filter = ("status",)
    search_fields = ("student__username", "classroom__name")
    readonly_fields = (
        "invitation_id",
        "classroom",
        "student",
        "invited_by",
        "status",
        "created_at",
        "responded_at",
    )
    list_select_related = ("classroom", "student", "invited_by")


@admin.register(ManagementAudit)
class ManagementAuditAdmin(ReadOnlyAdmin):
    list_display = ("action", "actor", "classroom", "target_user", "created_at")
    list_filter = ("action",)
    search_fields = ("actor__username", "target_user__username", "classroom__name")
    readonly_fields = (
        "actor",
        "action",
        "classroom",
        "target_user",
        "detail",
        "created_at",
    )
    list_select_related = ("actor", "classroom", "target_user")
    date_hierarchy = "created_at"
