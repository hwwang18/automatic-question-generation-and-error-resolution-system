"""教师代注册。角色由受限路由决定，不接受客户端提交的权限字段。"""
from django import forms
from django.contrib import messages
from django.contrib.auth.forms import UserCreationForm
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError
from django.shortcuts import redirect, render
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from app.auth.permissions import can_manage_teachers, login_required_view
from app.db.models import Classroom, Role, User
from app.services.management import create_student_account, create_teacher_account


class AccountForm(UserCreationForm):
    display_name = forms.CharField(label="姓名", max_length=64)

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ("username", "display_name")
        labels = {"username": "登录账号"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["password1"].label = "初始密码"
        self.fields["password1"].min_length = 8
        self.fields["password1"].widget.attrs["minlength"] = 8
        self.fields["password1"].help_text = "至少 8 个字符，请单独告知新用户。"
        self.fields["password2"].label = "确认密码"
        self.fields["password2"].help_text = ""

    def clean_password1(self):
        password = self.cleaned_data["password1"]
        if len(password) < 8 or not password.strip():
            raise forms.ValidationError("请设置至少 8 个字符的有效密码。")
        return password


class StudentForm(AccountForm):
    classroom = forms.ModelChoiceField(label="加入班级", queryset=Classroom.objects.none(),
                                       empty_label="请选择班级")

    def __init__(self, *args, teacher, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["password1"].help_text = "至少 8 位，每人单独设置并私下发放，首次登录须更换。"
        self.fields["classroom"].queryset = teacher.teaching_classes.order_by("name")
        self.order_fields(["classroom", "username", "display_name"])


class TeacherForm(AccountForm):
    course_name = forms.CharField(label="新课程名称", max_length=128)
    class_name = forms.CharField(label="新班级名称", max_length=128)


@sensitive_post_parameters("password1", "password2")
@login_required_view
@require_http_methods(["GET", "POST"])
def register(request, *, role):
    if role == Role.TEACHER:
        if not can_manage_teachers(request.user):
            raise PermissionDenied("当前账号无权创建教师")
    elif getattr(request.user, "role", None) != Role.TEACHER:
        raise PermissionDenied("当前账号无权创建学生")

    data = request.POST if request.method == "POST" else None
    student = role == Role.STUDENT
    form = StudentForm(data, teacher=request.user) if student else TeacherForm(data)
    if student and request.method == "GET":
        form.initial["classroom"] = request.GET.get("class_id") or request.session.get("teacher_class_id")
    if request.method == "POST" and form.is_valid():
        try:
            if student:
                account, classroom = create_student_account(actor=request.user, form=form)
            else:
                account, classroom = create_teacher_account(actor=request.user, form=form)
        except IntegrityError:
            username = form.cleaned_data["username"]
            if not User.objects.filter(username=username).exists():
                raise
            form.add_error("username", "登录账号已存在，请换一个。")
        else:
            action = "已加入" if student else "已负责"
            messages.success(request, f"{account.get_role_display()}账号 {account.username} 创建成功，{action}「{classroom.name}」。")
            return redirect(request.path)
    return render(request, "teacher/register.html", {
        "form": form,
        "student": student,
        "nav_section": "register",
        "can_create_teacher": can_manage_teachers(request.user),
    })
