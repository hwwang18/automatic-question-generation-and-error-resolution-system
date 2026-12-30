"""R6 账号与班级管理：最小权限、邀请确认与只增审计。"""
from __future__ import annotations

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from app.auth.permissions import can_manage_teachers
from app.core.ids import new_id
from app.db import models as db


def record_management_audit(
    actor, action, *, classroom=None, target_user=None, detail=None
):
    return db.ManagementAudit.objects.create(
        actor=actor,
        action=action,
        classroom=classroom,
        target_user=target_user,
        detail=detail or {},
    )


def _prepare_new_account(form, role):
    account = form.save(commit=False)
    account.role = role
    account.must_change_password = role == db.Role.STUDENT
    account.is_staff = False
    account.is_superuser = False
    account.is_active = True
    account.save()
    account.groups.clear()
    account.user_permissions.clear()
    return account


@transaction.atomic
def create_teacher_account(*, actor, form):
    if not can_manage_teachers(actor):
        raise PermissionDenied("只有授权管理员可以创建教师账号")
    account = _prepare_new_account(form, db.Role.TEACHER)
    course = db.Course.objects.create(name=form.cleaned_data["course_name"])
    classroom = db.Classroom.objects.create(
        class_id=new_id("cls_"),
        name=form.cleaned_data["class_name"],
        teacher=account,
        course=course,
    )
    record_management_audit(
        actor,
        db.ManagementAuditAction.TEACHER_CREATED,
        classroom=classroom,
        target_user=account,
        detail={
            "username": account.username,
            "course_id": course.pk,
            "classroom_id": classroom.pk,
        },
    )
    return account, classroom


@transaction.atomic
def create_student_account(*, actor, form):
    if getattr(actor, "role", None) != db.Role.TEACHER:
        raise PermissionDenied("只有教师可以在本班创建学生")
    classroom = form.cleaned_data["classroom"]
    if classroom.teacher_id != actor.pk:
        raise PermissionDenied("只能在本班创建学生")
    account = _prepare_new_account(form, db.Role.STUDENT)
    db.ClassMembership.objects.create(classroom=classroom, student=account)
    record_management_audit(
        actor,
        db.ManagementAuditAction.STUDENT_CREATED,
        classroom=classroom,
        target_user=account,
        detail={"username": account.username, "classroom_id": classroom.pk},
    )
    return account, classroom


@transaction.atomic
def invite_existing_student(*, actor, classroom, username):
    if getattr(actor, "role", None) != db.Role.TEACHER or classroom.teacher_id != actor.pk:
        raise PermissionDenied("只能邀请学生加入本人负责的班级")
    student = db.User.objects.filter(
        username=username, role=db.Role.STUDENT, is_active=True
    ).first()
    if student is None:
        return None, "missing"
    if db.ClassMembership.objects.filter(classroom=classroom, student=student).exists():
        return None, "member"
    invitation, created = db.ClassInvitation.objects.get_or_create(
        classroom=classroom,
        student=student,
        status=db.ClassInvitationStatus.PENDING,
        defaults={"invited_by": actor},
    )
    if created:
        record_management_audit(
            actor,
            db.ManagementAuditAction.INVITATION_CREATED,
            classroom=classroom,
            target_user=student,
            detail={"invitation_id": invitation.pk, "username": student.username},
        )
    return invitation, "created" if created else "pending"


@transaction.atomic
def accept_invitation(*, actor, invitation_id):
    if getattr(actor, "role", None) != db.Role.STUDENT:
        raise PermissionDenied("只有学生可以确认班级邀请")
    invitation = (
        db.ClassInvitation.objects.select_for_update()
        .select_related("classroom")
        .filter(
            pk=invitation_id,
            student_id=actor.pk,
            status=db.ClassInvitationStatus.PENDING,
        )
        .first()
    )
    if invitation is None:
        return None
    _, created = db.ClassMembership.objects.get_or_create(
        classroom=invitation.classroom, student=actor
    )
    invitation.status = db.ClassInvitationStatus.ACCEPTED
    invitation.responded_at = timezone.now()
    invitation.save(update_fields=["status", "responded_at"])
    record_management_audit(
        actor,
        db.ManagementAuditAction.INVITATION_ACCEPTED,
        classroom=invitation.classroom,
        target_user=actor,
        detail={"invitation_id": invitation.pk, "membership_created": created},
    )
    return invitation


@transaction.atomic
def decline_invitation(*, actor, invitation_id):
    if getattr(actor, "role", None) != db.Role.STUDENT:
        raise PermissionDenied("只有学生可以回应班级邀请")
    invitation = (
        db.ClassInvitation.objects.select_for_update()
        .select_related("classroom")
        .filter(
            pk=invitation_id,
            student_id=actor.pk,
            status=db.ClassInvitationStatus.PENDING,
        )
        .first()
    )
    if invitation is None:
        return None
    invitation.status = db.ClassInvitationStatus.DECLINED
    invitation.responded_at = timezone.now()
    invitation.save(update_fields=["status", "responded_at"])
    record_management_audit(
        actor,
        db.ManagementAuditAction.INVITATION_DECLINED,
        classroom=invitation.classroom,
        target_user=actor,
        detail={"invitation_id": invitation.pk},
    )
    return invitation


@transaction.atomic
def cancel_invitation(*, actor, classroom, invitation_id):
    if getattr(actor, "role", None) != db.Role.TEACHER or classroom.teacher_id != actor.pk:
        raise PermissionDenied("只能撤回本人班级的邀请")
    invitation = (
        db.ClassInvitation.objects.select_for_update()
        .filter(
            pk=invitation_id,
            classroom=classroom,
            status=db.ClassInvitationStatus.PENDING,
        )
        .first()
    )
    if invitation is None:
        return None
    invitation.status = db.ClassInvitationStatus.CANCELLED
    invitation.responded_at = timezone.now()
    invitation.save(update_fields=["status", "responded_at"])
    record_management_audit(
        actor,
        db.ManagementAuditAction.INVITATION_CANCELLED,
        classroom=classroom,
        target_user=invitation.student,
        detail={"invitation_id": invitation.pk},
    )
    return invitation


@transaction.atomic
def remove_class_member(*, actor, classroom, student_id):
    if getattr(actor, "role", None) != db.Role.TEACHER or classroom.teacher_id != actor.pk:
        raise PermissionDenied("只能移除本人班级的成员")
    membership = (
        db.ClassMembership.objects.select_related("student")
        .filter(classroom=classroom, student_id=student_id)
        .first()
    )
    if membership is None:
        return None
    student = membership.student
    membership.delete()
    record_management_audit(
        actor,
        db.ManagementAuditAction.MEMBER_REMOVED,
        classroom=classroom,
        target_user=student,
        detail={"username": student.username},
    )
    return student
