"""Django ORM 数据模型（成员乙维护）。

与 ``app/core/schemas.py`` 的 Pydantic 契约一一对应，字段命名尽量保持业务语义
（``class_id`` / ``kp_id`` / ``q_id``），方便甲、丙直接按契约取值。

跨模块约定：
- 业务主键使用短字符串（``t01``、``cls_01``、``Q07-1``），便于演示、Trace 与人工排查；
- 嵌套结构（锚点、选项错因、报告内容）用 ``JSONField`` 保存，避免过度拆表；
- 历史记录（Attempt / WrongItem / ReviewReport）不随题目删除而级联删除，用 ``PROTECT`` 保痕。
"""

from __future__ import annotations

from django.conf import settings
from django.contrib.auth.models import AbstractUser, UserManager
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import models

from app.core import schemas
from app.core.ids import new_id


def _uid() -> str:
    return new_id()


# ---------------------------------------------------------------------------
# 1. 账号、课程与班级
# ---------------------------------------------------------------------------


class Role(models.TextChoices):
    TEACHER = "teacher", "教师"
    STUDENT = "student", "学生"


class AccountManager(UserManager):
    def _create_user_object(self, username, email, password, **extra_fields):
        # Django allows createsuperuser to bypass the interactive validator.
        if not settings.DEBUG:
            validate_password(password or "")
        return super()._create_user_object(username, email, password, **extra_fields)


class User(AbstractUser):
    """统一账号表：教师和学生用 ``role`` 区分（《项目概述》§4.5）。

    继承 ``AbstractUser`` 以复用 Django 的密码散列、会话与认证后端；
    主键改用短字符串（``t01`` / ``s01``），便于业务记录与 Trace 引用。
    """

    id = models.CharField(primary_key=True, max_length=32, default=_uid, editable=False)
    objects = AccountManager()
    must_change_password = models.BooleanField(default=False)

    def check_password(self, raw_password):
        if not super().check_password(raw_password):
            return False
        if not settings.DEBUG:
            try:
                validate_password(raw_password, self)
            except ValidationError:
                return False
        return True

    display_name = models.CharField("显示姓名", max_length=64, blank=True)
    role = models.CharField("角色", max_length=16, choices=Role.choices, default=Role.STUDENT)

    class Meta:
        db_table = "app_user"
        verbose_name = "账号"
        verbose_name_plural = "账号"

    def __str__(self) -> str:
        return f"{self.display_name or self.username}（{self.get_role_display()}）"

    @property
    def is_teacher(self) -> bool:
        return self.role == Role.TEACHER

    @property
    def is_student(self) -> bool:
        return self.role == Role.STUDENT

    def to_schema(self) -> schemas.UserAccount:
        return schemas.UserAccount(
            user_id=self.pk,
            username=self.username,
            display_name=self.display_name or self.username,
            role=self.role,
        )


class Course(models.Model):
    id = models.CharField(primary_key=True, max_length=32, default=_uid, editable=False)
    name = models.CharField(max_length=128)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "app_course"
        verbose_name = "课程"
        verbose_name_plural = "课程"

    def __str__(self) -> str:
        return self.name


class Classroom(models.Model):
    class_id = models.CharField(primary_key=True, max_length=32, editable=False)
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name="classes")
    name = models.CharField(max_length=128)
    teacher = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="teaching_classes",
        verbose_name="负责教师",
    )
    students = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        through="ClassMembership",
        related_name="enrolled_classes",
        verbose_name="学生",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "app_classroom"
        verbose_name = "班级"
        verbose_name_plural = "班级"

    def __str__(self) -> str:
        return self.name

    @property
    def student_ids(self) -> list[str]:
        return list(
            ClassMembership.objects.filter(classroom=self).values_list(
                "student_id", flat=True
            )
        )

    def to_schema(self) -> schemas.Classroom:
        return schemas.Classroom(
            class_id=self.pk,
            course_id=self.course_id,
            name=self.name,
            teacher_id=self.teacher_id,
            student_ids=self.student_ids,
        )


class ClassMembership(models.Model):
    """``(class_id, student_id)`` 成员关系（《项目概述》§4.5）。"""

    classroom = models.ForeignKey(
        Classroom, on_delete=models.CASCADE, related_name="memberships"
    )
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="memberships"
    )
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "app_class_membership"
        unique_together = [("classroom", "student")]
        verbose_name = "班级成员"
        verbose_name_plural = "班级成员"


class ClassInvitationStatus(models.TextChoices):
    PENDING = "pending", "待确认"
    ACCEPTED = "accepted", "已接受"
    DECLINED = "declined", "已拒绝"
    CANCELLED = "cancelled", "已撤回"


class ClassInvitation(models.Model):
    """已有学生账号加入班级前的确认记录，教师不能直接写入成员关系。"""

    invitation_id = models.CharField(
        primary_key=True, max_length=32, default=_uid, editable=False
    )
    classroom = models.ForeignKey(
        Classroom, on_delete=models.CASCADE, related_name="invitations"
    )
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="class_invitations",
    )
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="sent_class_invitations",
    )
    status = models.CharField(
        max_length=16,
        choices=ClassInvitationStatus.choices,
        default=ClassInvitationStatus.PENDING,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    responded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "app_class_invitation"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["classroom", "student"],
                condition=models.Q(status="pending"),
                name="one_pending_class_invitation",
            )
        ]
        indexes = [
            models.Index(fields=["student", "status"]),
            models.Index(fields=["classroom", "status"]),
        ]
        verbose_name = "班级邀请"
        verbose_name_plural = "班级邀请"


class ManagementAuditAction(models.TextChoices):
    TEACHER_CREATED = "teacher_created", "创建教师账号"
    STUDENT_CREATED = "student_created", "创建学生账号"
    CLASS_CREATED = "class_created", "创建班级"
    CLASS_RENAMED = "class_renamed", "重命名班级"
    INVITATION_CREATED = "invitation_created", "发送班级邀请"
    INVITATION_ACCEPTED = "invitation_accepted", "接受班级邀请"
    INVITATION_DECLINED = "invitation_declined", "拒绝班级邀请"
    INVITATION_CANCELLED = "invitation_cancelled", "撤回班级邀请"
    MEMBER_REMOVED = "member_removed", "移出班级成员"


class ManagementAudit(models.Model):
    """账号与班级管理操作的只增审计记录，供授权管理员在后台查看。"""

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="management_actions",
    )
    action = models.CharField(max_length=32, choices=ManagementAuditAction.choices)
    classroom = models.ForeignKey(
        Classroom,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="management_audits",
    )
    target_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="management_targets",
    )
    detail = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "app_management_audit"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["actor", "created_at"]),
            models.Index(fields=["classroom", "created_at"]),
        ]
        verbose_name = "管理审计"
        verbose_name_plural = "管理审计"


# ---------------------------------------------------------------------------
# 2. 课件、原文块与建库任务（甲使用；表结构由乙维护）
# ---------------------------------------------------------------------------


class FileType(models.TextChoices):
    PPTX = "pptx", "PPTX"
    PDF = "pdf", "PDF"


class Document(models.Model):
    """一次上传形成的不可混淆的课件版本（重传产生新版本）。"""

    document_id = models.CharField(primary_key=True, max_length=64, editable=False)
    classroom = models.ForeignKey(
        Classroom, on_delete=models.CASCADE, related_name="documents"
    )
    course = models.ForeignKey(Course, on_delete=models.PROTECT, related_name="documents")
    file_type = models.CharField(max_length=8, choices=FileType.choices)
    version = models.PositiveIntegerField(default=1)
    publication_enabled = models.BooleanField(default=True)
    publication_version = models.PositiveIntegerField(default=0)
    original_name = models.CharField(max_length=255)
    stored_path = models.CharField(max_length=500)
    file_size = models.PositiveBigIntegerField(default=0)
    page_count = models.PositiveIntegerField(default=0)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="uploads"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "app_document"
        unique_together = [("classroom", "original_name", "version")]
        ordering = ["-created_at"]
        verbose_name = "课件版本"
        verbose_name_plural = "课件版本"


class DocumentBlock(models.Model):
    """解析后的原文块：A2 出题/A3 讲解必须读取原文，不允许只喂 summary。"""

    document = models.ForeignKey(
        Document, on_delete=models.CASCADE, related_name="blocks"
    )
    page = models.PositiveIntegerField()
    block_id = models.CharField(max_length=64)
    section_path = models.CharField(max_length=255, blank=True, default="")
    raw_text = models.TextField()
    norm_text = models.TextField()
    index_map = models.JSONField(default=list, blank=True)

    class Meta:
        db_table = "app_document_block"
        unique_together = [("document", "block_id")]
        ordering = ["page", "block_id"]
        verbose_name = "原文块"
        verbose_name_plural = "原文块"

    def to_schema(self) -> schemas.ParsedBlock:
        return schemas.ParsedBlock(
            document_id=self.document_id,
            page=self.page,
            block_id=self.block_id,
            section_path=self.section_path,
            raw_text=self.raw_text,
            norm_text=self.norm_text,
            index_map=list(self.index_map or []),
        )


class BuildJobStatus(models.TextChoices):
    QUEUED = "queued", "排队中"
    RUNNING = "running", "处理中"
    SUCCEEDED = "succeeded", "成功"
    FAILED = "failed", "失败"
    INTERRUPTED = "interrupted", "中断"


class BuildJob(models.Model):
    diagnostics = models.JSONField(default=dict)
    retry_count = models.PositiveIntegerField(default=0)
    run_token = models.CharField(max_length=64, default="", blank=True)
    job_id = models.CharField(primary_key=True, max_length=64, editable=False)
    document = models.ForeignKey(
        Document, on_delete=models.PROTECT, related_name="jobs"
    )
    classroom = models.ForeignKey(
        Classroom, on_delete=models.CASCADE, related_name="jobs"
    )
    course = models.ForeignKey(Course, on_delete=models.PROTECT, related_name="jobs")
    status = models.CharField(
        max_length=16, choices=BuildJobStatus.choices, default=BuildJobStatus.QUEUED
    )
    progress_stage = models.CharField(max_length=64, default="queued")
    kp_count = models.PositiveIntegerField(default=0)
    active_question_count = models.PositiveIntegerField(default=0)
    needs_review_count = models.PositiveIntegerField(default=0)
    error_message = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "app_build_job"
        ordering = ["-created_at"]
        verbose_name = "建库任务"
        verbose_name_plural = "建库任务"


class BuildExecutionStatus(models.TextChoices):
    RUNNING = "running", "执行中"
    SUCCEEDED = "succeeded", "成功"
    FAILED = "failed", "失败"
    INTERRUPTED = "interrupted", "中断"
    CANCELLED = "cancelled", "已取消"


class BuildExecution(models.Model):
    """一次建库执行批次：不可覆盖地保留候选、诊断与失败原因。"""

    run_id = models.CharField(primary_key=True, max_length=128)
    job = models.ForeignKey(BuildJob, on_delete=models.CASCADE, related_name="executions")
    run_token = models.CharField(max_length=64, unique=True)
    status = models.CharField(
        max_length=16,
        choices=BuildExecutionStatus.choices,
        default=BuildExecutionStatus.RUNNING,
    )
    target_question_count = models.PositiveIntegerField(default=0)
    diagnostics = models.JSONField(default=dict)
    failure_stage = models.CharField(max_length=32, blank=True, default="")
    failure_message = models.TextField(blank=True, default="")
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "app_build_execution"
        ordering = ["-started_at"]
        indexes = [
            models.Index(fields=["job", "status"]),
            models.Index(fields=["status", "started_at"]),
        ]
        verbose_name = "建库执行"
        verbose_name_plural = "建库执行"


# ---------------------------------------------------------------------------
# 3. 知识点与题目（A1/A2）
# ---------------------------------------------------------------------------


class KnowledgePoint(models.Model):
    kp_id = models.CharField(primary_key=True, max_length=64, editable=False)
    course = models.ForeignKey(Course, on_delete=models.PROTECT, related_name="knowledge_points")
    classroom = models.ForeignKey(
        Classroom, on_delete=models.CASCADE, related_name="knowledge_points"
    )
    title = models.CharField(max_length=255)
    summary = models.TextField()
    # list[Anchor] 的 JSON 副本；权威出处以 sources 为准
    sources = models.JSONField(default=list)
    primary = models.PositiveIntegerField(default=0)
    also_on_pages = models.JSONField(default=list, blank=True)
    kind = models.CharField(max_length=32, blank=True, default="")
    difficulty = models.FloatField(default=0.5)
    prerequisites = models.JSONField(default=list, blank=True)
    confidence = models.FloatField(default=1.0)
    status = models.CharField(max_length=16, default="active")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "app_knowledge_point"
        ordering = ["kp_id"]
        verbose_name = "知识点"
        verbose_name_plural = "知识点"

    def to_schema(self) -> schemas.KnowledgePoint:
        sources = [schemas.Anchor.model_validate(item) for item in (self.sources or [])]
        return schemas.KnowledgePoint(
            kp_id=self.pk,
            course_id=self.course_id,
            class_id=self.classroom_id,
            title=self.title,
            summary=self.summary,
            sources=sources,
            primary=self.primary,
            also_on_pages=list(self.also_on_pages or []),
            kind=self.kind or None,
            difficulty=self.difficulty,
            prerequisites=list(self.prerequisites or []),
            confidence=self.confidence,
            status=self.status,
        )


class QuestionType(models.TextChoices):
    SINGLE_CHOICE = "single_choice", "四选一单选题"


class QuestionStatus(models.TextChoices):
    ACTIVE = "active", "已开放"
    NEEDS_REVIEW = "needs_review", "待复核"
    REJECTED = "rejected", "已退回"


class Question(models.Model):
    q_id = models.CharField(primary_key=True, max_length=64, editable=False)
    kp = models.ForeignKey(
        KnowledgePoint, on_delete=models.PROTECT, related_name="questions"
    )
    type = models.CharField(
        max_length=16, choices=QuestionType.choices, default=QuestionType.SINGLE_CHOICE
    )
    stem = models.TextField()
    stem_fingerprint = models.CharField(max_length=64, db_index=True, editable=False, default="")
    scope_id = models.CharField(max_length=32, editable=False, default="")
    decision_reason = models.TextField(blank=True, default="")
    answer = models.CharField(max_length=1)
    evidence = models.JSONField(default=dict)  # Anchor 的 JSON 副本
    build_execution = models.ForeignKey(
        BuildExecution,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="questions",
        verbose_name="建库执行",
    )
    variant_of = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="variants",
        verbose_name="原题",
    )
    variant_axis = models.CharField(max_length=16, blank=True, default="")
    difficulty = models.FloatField(default=0.5)
    status = models.CharField(
        max_length=16, choices=QuestionStatus.choices, default=QuestionStatus.ACTIVE
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        from app.core.fingerprints import fingerprint

        fields = kwargs.get("update_fields")
        if fields is None or {"stem", "kp", "kp_id"}.intersection(fields):
            self.stem_fingerprint = fingerprint(self.stem)
            self.scope_id = self.kp.classroom_id
            if fields is not None:
                kwargs["update_fields"] = set(fields) | {"stem_fingerprint", "scope_id"}
        return super().save(*args, **kwargs)

    class Meta:
        db_table = "app_question"
        constraints = [models.UniqueConstraint(
            fields=["scope_id", "stem_fingerprint"],
            condition=models.Q(status="active", variant_of__isnull=True),
            name="one_active_stem_per_class",
        )]
        ordering = ["q_id"]
        indexes = [
            models.Index(fields=["kp", "status"]),
            models.Index(fields=["variant_of"]),
        ]
        verbose_name = "题目"
        verbose_name_plural = "题目"

    def to_schema(self) -> schemas.Question:
        options = [
            schemas.Option(id=item.option_id, text=item.text, why_wrong=item.why_wrong or None)
            for item in self.options.all()
        ]
        return schemas.Question(
            q_id=self.pk,
            kp_id=self.kp_id,
            type=self.type,
            stem=self.stem,
            options=options,
            answer=self.answer,
            evidence=schemas.Anchor.model_validate(self.evidence),
            variant_of=self.variant_of_id,
            variant_axis=self.variant_axis or None,
            difficulty=self.difficulty,
            status=self.status,
        )


class QuestionOption(models.Model):
    question = models.ForeignKey(Question, on_delete=models.CASCADE, related_name="options")
    option_id = models.CharField(max_length=1)
    text = models.TextField()
    why_wrong = models.TextField(blank=True, default="")
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        db_table = "app_question_option"
        unique_together = [("question", "option_id")]
        ordering = ["order", "option_id"]
        verbose_name = "选项"
        verbose_name_plural = "选项"


# ---------------------------------------------------------------------------
# 4. 作答、反馈、错题生命周期（丙使用；表结构由乙维护）
# ---------------------------------------------------------------------------


class Attempt(models.Model):
    attempt_id = models.CharField(primary_key=True, max_length=64)
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="attempts"
    )
    classroom = models.ForeignKey(Classroom, on_delete=models.PROTECT, related_name="attempts")
    question = models.ForeignKey(Question, on_delete=models.PROTECT, related_name="attempts")
    answer = models.CharField(max_length=1)
    is_correct = models.BooleanField()
    latency_s = models.FloatField(default=0.0)
    created_at = models.DateTimeField()
    variant_assignment = models.ForeignKey(
        "VariantAssignment",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="attempts",
    )
    # 显式记录「这次作答已被计入哪次复盘」，替代用时间戳水位线判断新增作答
    # （时间戳在同一微秒会撞车，导致新作答被漏算）。
    reviewed_in = models.ForeignKey(
        "ReviewReport",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="consumed_attempts",
        verbose_name="已计入的复盘",
    )

    class Meta:
        db_table = "app_attempt"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["student", "classroom"]),
            models.Index(fields=["question"]),
            models.Index(fields=["student", "classroom", "question", "-created_at"],
                         name="attempt_latest_by_q"),
            models.Index(fields=["student", "classroom", "-created_at"],
                         name="attempt_history_page"),
        ]
        verbose_name = "作答"
        verbose_name_plural = "作答"


class Feedback(models.Model):
    feedback_id = models.CharField(primary_key=True, max_length=64, editable=False)
    attempt = models.OneToOneField(
        Attempt, on_delete=models.CASCADE, related_name="feedback"
    )
    misconception = models.TextField()
    why_wrong = models.TextField(blank=True, default="")
    evidence = models.JSONField(null=True, blank=True)
    contrast = models.TextField(blank=True, default="")
    hint = models.TextField()
    degraded = models.BooleanField(default=False)
    instant_variant = models.ForeignKey(
        Question, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "app_feedback"
        verbose_name = "讲解"
        verbose_name_plural = "讲解"


class QuestionReview(models.Model):
    question = models.ForeignKey(Question, on_delete=models.PROTECT, related_name="reviews")
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    decision = models.CharField(max_length=16)
    note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class WrongItem(models.Model):
    generation_token = models.CharField(max_length=64, default="", blank=True)
    generation_until = models.DateTimeField(null=True, blank=True)
    wrong_id = models.CharField(primary_key=True, max_length=64, editable=False)
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="wrong_items"
    )
    classroom = models.ForeignKey(Classroom, on_delete=models.PROTECT, related_name="wrong_items")
    kp = models.ForeignKey(KnowledgePoint, on_delete=models.PROTECT, related_name="wrong_items")
    state = models.CharField(max_length=16, default="PENDING")
    cycle_no = models.PositiveIntegerField(default=1)
    variant_count = models.PositiveIntegerField(default=0)
    max_variants = models.PositiveIntegerField(default=3)
    first_wrong_at = models.DateTimeField()
    last_event_at = models.DateTimeField()
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by_attempt = models.ForeignKey(
        Attempt, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        db_table = "app_wrong_item"
        unique_together = [("student", "classroom", "kp")]
        indexes = [models.Index(fields=["classroom", "kp"])]
        verbose_name = "错题项"
        verbose_name_plural = "错题项"


class WrongItemSource(models.Model):
    wrong = models.ForeignKey(WrongItem, on_delete=models.CASCADE, related_name="sources")
    attempt = models.OneToOneField(
        Attempt, on_delete=models.CASCADE, related_name="wrong_source"
    )
    cycle_no = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "app_wrong_item_source"
        verbose_name = "错题来源"
        verbose_name_plural = "错题来源"


class WrongEventType(models.TextChoices):
    OPEN = "OPEN", "打开"
    SOURCE_ADDED = "SOURCE_ADDED", "新增来源"
    VARIANT_WRONG = "VARIANT_WRONG", "变式答错"
    STUBBORN = "STUBBORN", "顽固"
    REVISIT_OK = "REVISIT_OK", "回访正确"
    REOPEN = "REOPEN", "重开"
    BLOCKED = "BLOCKED", "阻塞"
    RESOLVED = "RESOLVED", "消解"


class WrongEvent(models.Model):
    before_state = models.CharField(max_length=16, blank=True, default="")
    after_state = models.CharField(max_length=16, blank=True, default="")
    question_ref = models.CharField(max_length=128, blank=True, default="")
    policy_limit = models.PositiveIntegerField(null=True)
    wrong = models.ForeignKey(WrongItem, on_delete=models.CASCADE, related_name="events")
    at = models.DateTimeField()
    type = models.CharField(max_length=16, choices=WrongEventType.choices)
    cycle_no = models.PositiveIntegerField(default=1)
    attempt = models.ForeignKey(
        Attempt, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    detail = models.TextField(blank=True, default="")

    class Meta:
        db_table = "app_wrong_event"
        ordering = ["id"]
        verbose_name = "错题事件"
        verbose_name_plural = "错题事件"


class VariantAssignment(models.Model):
    revoked = models.BooleanField(default=False)
    assignment_id = models.CharField(primary_key=True, max_length=64, editable=False)
    wrong = models.ForeignKey(WrongItem, on_delete=models.CASCADE, related_name="assignments")
    cycle_no = models.PositiveIntegerField(default=1)
    question = models.ForeignKey(Question, on_delete=models.PROTECT, related_name="assignments")
    kind = models.CharField(max_length=16, default="practice")
    consumed = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "app_variant_assignment"
        constraints = [models.UniqueConstraint(
            fields=["wrong", "cycle_no"], condition=models.Q(consumed=False, revoked=False),
            name="one_open_variant_per_cycle")]
        unique_together = [("wrong", "cycle_no", "question")]
        verbose_name = "变式分配"
        verbose_name_plural = "变式分配"


# ---------------------------------------------------------------------------
# 5. 复盘、计划与班级聚合（丙使用；表结构由乙维护）
# ---------------------------------------------------------------------------


class ReviewReport(models.Model):
    report_id = models.CharField(primary_key=True, max_length=64, editable=False)
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="review_reports"
    )
    course = models.ForeignKey(Course, on_delete=models.PROTECT, related_name="review_reports")
    classroom = models.ForeignKey(
        Classroom, on_delete=models.PROTECT, related_name="review_reports"
    )
    generated_at = models.DateTimeField()
    summary = models.JSONField(default=dict)
    weak_kps = models.JSONField(default=list)
    narrative_md = models.TextField(blank=True, default="")

    class Meta:
        db_table = "app_review_report"
        ordering = ["-generated_at"]
        verbose_name = "复盘报告"
        verbose_name_plural = "复盘报告"


class ReviewPlan(models.Model):
    executable = models.BooleanField(default=False)
    superseded = models.BooleanField(default=False)
    report = models.OneToOneField(ReviewReport, on_delete=models.CASCADE, null=True, related_name="plan")
    plan_id = models.CharField(primary_key=True, max_length=64, editable=False)
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="review_plans"
    )
    classroom = models.ForeignKey(Classroom, on_delete=models.PROTECT, related_name="review_plans")
    rounds = models.JSONField(default=list)
    estimate_min = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "app_review_plan"
        ordering = ["-created_at"]
        verbose_name = "复习计划"
        verbose_name_plural = "复习计划"


class ReviewTask(models.Model):
    plan = models.ForeignKey(ReviewPlan, on_delete=models.CASCADE, related_name="tasks")
    wrong = models.ForeignKey(WrongItem, on_delete=models.PROTECT)
    cycle_no = models.PositiveIntegerField()
    round_no = models.PositiveSmallIntegerField()
    position = models.PositiveSmallIntegerField()
    document_id = models.CharField(max_length=64)
    publication_version = models.PositiveIntegerField()
    available_at = models.DateTimeField()
    status = models.CharField(max_length=12, default="pending")
    assignment = models.OneToOneField(VariantAssignment, null=True, on_delete=models.PROTECT)
    completed_attempt = models.OneToOneField(Attempt, null=True, on_delete=models.PROTECT)
    completed_at = models.DateTimeField(null=True)

    class Meta:
        ordering = ("position",)
        constraints = [
            models.UniqueConstraint(fields=["plan", "position"], name="unique_review_task_position"),
        ]


class ClassReport(models.Model):
    class_report_id = models.CharField(primary_key=True, max_length=64, editable=False)
    classroom = models.ForeignKey(
        Classroom, on_delete=models.CASCADE, related_name="class_reports"
    )
    course = models.ForeignKey(Course, on_delete=models.PROTECT, related_name="class_reports")
    generated_at = models.DateTimeField()
    students = models.PositiveIntegerField(default=0)
    kp_weakness = models.JSONField(default=list)
    item_quality = models.JSONField(default=dict)

    class Meta:
        db_table = "app_class_report"
        ordering = ["-generated_at"]
        verbose_name = "班级聚合报告"
        verbose_name_plural = "班级聚合报告"


class OnlineJob(models.Model):
    """A durable follow-up request. Only its current lease holder may publish."""
    job_id = models.CharField(primary_key=True, max_length=64)
    request_key = models.CharField(max_length=64, unique=True)
    attempt = models.ForeignKey(Attempt, on_delete=models.CASCADE, related_name="online_jobs")
    wrong = models.ForeignKey(WrongItem, on_delete=models.CASCADE, related_name="online_jobs")
    review_task = models.ForeignKey(ReviewTask, null=True, on_delete=models.CASCADE)
    assignment = models.ForeignKey(VariantAssignment, null=True, on_delete=models.SET_NULL)
    intent = models.CharField(max_length=16)
    document_id = models.CharField(max_length=64)
    publication_version = models.PositiveIntegerField()
    cycle_no = models.PositiveIntegerField()
    event_at = models.DateTimeField()
    status = models.CharField(max_length=16, default="queued")
    token = models.CharField(max_length=64, blank=True)
    lease_until = models.DateTimeField(null=True)
    deadline = models.DateTimeField()
    runs = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    message = models.CharField(max_length=200, blank=True)

    class Meta:
        db_table = "app_online_job"
        indexes = [models.Index(fields=["status", "created_at"], name="online_queue_order"),
                   models.Index(fields=["status", "lease_until"], name="online_expired")]
