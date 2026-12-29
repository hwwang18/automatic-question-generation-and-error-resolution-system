"""教师代注册。角色由受限路由决定，不接受客户端提交的权限字段。"""
from django import forms
from django.contrib import messages
from django.contrib.auth.forms import UserCreationForm
from django.db import IntegrityError, transaction
from django.shortcuts import redirect, render
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from app.auth.permissions import teacher_required
from app.core.ids import new_id
from app.db.models import Classroom, ClassMembership, Course, Role, User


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
        self.fields["classroom"].queryset = teacher.teaching_classes.order_by("name")
        self.order_fields(["classroom", "username", "display_name"])


class TeacherForm(AccountForm):
    course_name = forms.CharField(label="新课程名称", max_length=128)
    class_name = forms.CharField(label="新班级名称", max_length=128)


@sensitive_post_parameters("password1", "password2")
@teacher_required
@require_http_methods(["GET", "POST"])
def register(request, *, role):
    data = request.POST if request.method == "POST" else None
    student = role == Role.STUDENT
    form = StudentForm(data, teacher=request.user) if student else TeacherForm(data)
    if student and request.method == "GET":
        form.initial["classroom"] = request.GET.get("class_id") or request.session.get("teacher_class_id")
    if request.method == "POST" and form.is_valid():
        account = form.save(commit=False)
        account.role = role
        try:
            with transaction.atomic():
                account.save()
                if student:
                    classroom = form.cleaned_data["classroom"]
                    ClassMembership.objects.create(classroom=classroom, student=account)
                else:
                    course = Course.objects.create(name=form.cleaned_data["course_name"])
                    classroom = Classroom.objects.create(
                        class_id=new_id("cls_"), name=form.cleaned_data["class_name"],
                        teacher=account, course=course,
                    )
        except IntegrityError:
            if not User.objects.filter(username=account.username).exists():
                raise
            form.add_error("username", "登录账号已存在，请换一个。")
        else:
            action = "已加入" if student else "已负责"
            messages.success(request, f"{account.get_role_display()}账号 {account.username} 创建成功，{action}「{classroom.name}」。")
            return redirect(request.path)
    return render(request, "teacher/register.html", {
        "form": form, "student": student, "nav_section": "register",
    })
