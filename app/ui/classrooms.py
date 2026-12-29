"""教师班级管理。所有写入操作均限定在当前教师的班级内。"""
from django import forms
from django.contrib import messages
from django.db import transaction
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from app.auth.permissions import teacher_required
from app.core.ids import new_id
from app.db.models import Classroom, ClassMembership, Course, Role, User


class NewClassForm(forms.Form):
    name = forms.CharField(label="班级名称", max_length=128)
    course = forms.ModelChoiceField(label="已有课程", queryset=Course.objects.none(),
                                    required=False, empty_label="使用下方新课程")
    new_course = forms.CharField(label="新课程名称", max_length=128, required=False)

    def __init__(self, teacher, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.classes = teacher.teaching_classes
        self.fields["course"].queryset = Course.objects.filter(
            classes__teacher=teacher
        ).distinct().order_by("name")

    def clean(self):
        data = super().clean()
        if not self.errors:
            if bool(data.get("course")) == bool(data.get("new_course")):
                raise forms.ValidationError("请选择已有课程或填写新课程名称，二选一。")
            if self.classes.filter(name=data["name"]).exists():
                self.add_error("name", "你已管理同名班级，请换一个名称。")
        return data


@teacher_required
@require_http_methods(["GET", "POST"])
def create_class(request):
    form = NewClassForm(request.user, request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        with transaction.atomic():
            course = data["course"] or Course.objects.create(name=data["new_course"])
            cls = Classroom.objects.create(class_id=new_id("cls_"), teacher=request.user,
                                           name=data["name"], course=course)
        messages.success(request, f"已创建「{cls.name}」，现在可以添加学生。")
        return redirect("teacher_manage_class", class_id=cls.pk)
    return render(request, "teacher/create_class.html", {"form": form})


@teacher_required
@require_http_methods(["GET", "POST"])
def manage_class(request, class_id):
    owned = request.user.teaching_classes
    cls = get_object_or_404(owned.select_related("course"), pk=class_id)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "rename":
            name = request.POST.get("name", "").strip()
            if not name or len(name) > 128:
                messages.error(request, "班级名称须为 1 至 128 个字符。")
            elif owned.exclude(pk=cls.pk).filter(name=name).exists():
                messages.error(request, "你已管理同名班级，请换一个名称。")
            else:
                cls.name = name
                cls.save(update_fields=["name"])
                messages.success(request, "班级名称已更新。")
        elif action == "add":
            username = request.POST.get("username", "").strip()
            student = User.objects.filter(username=username, role=Role.STUDENT, is_active=True).first()
            if not student:
                messages.error(request, "未找到可用的学生账号，请检查登录账号或先注册。")
            else:
                _, created = ClassMembership.objects.get_or_create(classroom=cls, student=student)
                if created:
                    messages.success(request, f"已将 {student.username} 加入「{cls.name}」。")
                else:
                    messages.info(request, "该学生已在本班。")
        elif action == "remove":
            membership = get_object_or_404(cls.memberships, student_id=request.POST.get("student_id"))
            username = membership.student.username
            membership.delete()
            messages.success(request, f"已将 {username} 移出本班，账号和历史记录已保留。")
        else:
            return HttpResponseBadRequest("未知操作")
        return redirect("teacher_manage_class", class_id=cls.pk)
    if request.session.get("teacher_class_id") != cls.pk:
        request.session["teacher_class_id"] = cls.pk
    return render(request, "teacher/manage_class.html", {
        "classroom": cls,
        "roster": cls.memberships.select_related("student").order_by("student__username"),
    })
