"""核心数据契约（Pydantic v2）。

基于《项目概述》§4 与附录 C 定义，并补充了跨模块传递所需的中间契约。
变更规则：此文件属于共享冻结区，增删字段须三人群内同步并记录在 docs/reviews.md。
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator

# ---------------------------------------------------------------------------
# 基础枚举类型
# ---------------------------------------------------------------------------

Role = Literal["teacher", "student"]
DocumentType = Literal["pptx", "pdf"]
MatchLevel = Literal["exact", "normalized", "fuzzy"]
KPStatus = Literal["active", "low_confidence", "skipped"]
KPKind = Literal["definition", "causal", "classification", "step", "contrast"]
QuestionType = Literal["single_choice"]
QuestionStatus = Literal["active", "needs_review", "rejected"]
WrongState = Literal["PENDING", "RESOLVED", "STUBBORN", "BLOCKED"]
VariantAxis = Literal["context", "representation", "reverse", "distractor"]
VariantKind = Literal["practice", "recovery", "review"]
BuildJobStatus = Literal["queued", "running", "succeeded", "failed", "interrupted"]
WrongEventType = Literal[
    "OPEN",
    "SOURCE_ADDED",
    "VARIANT_WRONG",
    "STUBBORN",
    "REVISIT_OK",
    "REOPEN",
    "BLOCKED",
    "RESOLVED",
]


# ---------------------------------------------------------------------------
# 1. 文档解析与引文锚点（甲产出，全员复用）
# ---------------------------------------------------------------------------


class ParsedBlock(BaseModel):
    """单个经过清洗与归一化的文本块（以 block 为单位映射，不做全局偏移）。"""

    document_id: str
    page: int = Field(ge=1, description="PDF 物理页码或 PPTX 幻灯片序号，从 1 开始")
    block_id: str = Field(description="块标识，例如 p5-b2")
    section_path: str = Field(default="", description="章节路径，如 '第 3 章 > 3.2 过拟合'")
    raw_text: str
    norm_text: str
    raw_start: int = 0
    norm_start: int = 0
    index_map: list[int] = Field(
        default_factory=list,
        description="norm_text 字符索引到 raw_text 字符索引的映射",
    )


class SectionChunk(BaseModel):
    """按标题层级切分后的语义块，作为 A1 抽取的基本输入单元。"""

    document_id: str
    section_path: str
    pages: list[int] = Field(min_length=1)
    blocks: list[ParsedBlock] = Field(min_length=1)


class ParseReport(BaseModel):
    """解析阶段的诊断信息，用于覆盖率统计与异常排查。"""

    document_id: str
    file_type: DocumentType
    total_pages: int = Field(ge=0)
    skipped_pages: list[int] = Field(default_factory=list)
    needs_ocr_pages: list[int] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class Anchor(BaseModel):
    """引文锚点：偏移与 match 级别必须由确定性代码写入，严禁 LLM 生成。"""

    document_id: str
    page: int = Field(ge=1)
    block_id: str
    start: int = Field(ge=0, description="归一化文本的块内起始偏移")
    end: int = Field(ge=0, description="归一化文本的块内结束偏移")
    quote: str = Field(min_length=1, description="原文中的逐字片段")
    match: MatchLevel = "exact"
    occurrence: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _check_span(self) -> "Anchor":
        if self.end < self.start:
            raise ValueError("Anchor.end 不能小于 Anchor.start")
        return self

    @property
    def is_student_ready(self) -> bool:
        """学生端展示的引文必须为 exact 或 normalized。"""
        return self.match in ("exact", "normalized")


# ---------------------------------------------------------------------------
# 2. 知识点与建库任务（A1）
# ---------------------------------------------------------------------------


class KnowledgePoint(BaseModel):
    kp_id: str
    course_id: str
    class_id: str
    title: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    sources: list[Anchor] = Field(min_length=1)
    primary: int = Field(default=0, ge=0)
    also_on_pages: list[int] = Field(default_factory=list)
    kind: Optional[KPKind] = None
    difficulty: float = Field(ge=0.0, le=1.0)
    prerequisites: list[str] = Field(default_factory=list)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    status: KPStatus = "active"

    @model_validator(mode="after")
    def _check_primary_index(self) -> "KnowledgePoint":
        if self.primary >= len(self.sources):
            raise ValueError("KnowledgePoint.primary 越界")
        return self

    @property
    def primary_anchor(self) -> Anchor:
        return self.sources[self.primary]


class ExtractionMetrics(BaseModel):
    """对应《项目概述》§5.7 抽取覆盖率与引文分档统计。"""

    document_id: str
    total_sections: int = 0
    sections_with_candidates: int = 0
    sections_without_candidates: int = 0
    sections_failed: int = 0
    exact_count: int = 0
    normalized_count: int = 0
    fuzzy_count: int = 0
    failed_quote_count: int = 0
    candidate_decisions: list[dict] = Field(default_factory=list)


class BuildJob(BaseModel):
    """教师上传课件后的异步建库任务状态。"""

    job_id: str
    document_id: str
    class_id: str
    course_id: str
    file_type: DocumentType
    status: BuildJobStatus = "queued"
    progress_stage: str = "queued"
    kp_count: int = 0
    active_question_count: int = 0
    needs_review_count: int = 0
    diagnostics: dict = Field(default_factory=dict)
    retry_count: int = 0
    run_token: str = ""
    error_message: str = ""
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------------------
# 3. 题目与校验（A2）
# ---------------------------------------------------------------------------


class Option(BaseModel):
    id: Literal["A", "B", "C", "D"]
    text: str = Field(min_length=1)
    why_wrong: Optional[str] = None


class Question(BaseModel):
    """服务端完整题目对象（含答案与错因）。"""

    q_id: str
    kp_id: str
    type: QuestionType = "single_choice"
    stem: str = Field(min_length=1)
    options: list[Option] = Field(min_length=4, max_length=4)
    answer: Literal["A", "B", "C", "D"]
    evidence: Anchor
    variant_of: Optional[str] = None
    variant_axis: Optional[VariantAxis] = None
    difficulty: float = Field(ge=0.0, le=1.0)
    status: QuestionStatus = "active"

    @model_validator(mode="after")
    def _check_answer_and_options(self) -> "Question":
        option_ids = [o.id for o in self.options]
        if len(set(option_ids)) != 4:
            raise ValueError("选项 ID 必须互不相同（A/B/C/D）")
        if self.answer not in option_ids:
            raise ValueError("标准答案必须在选项 ID 集合内")
        return self


class StudentQuestionView(BaseModel):
    """答题前发给学生端的安全视图：严禁包含 answer、why_wrong 和 evidence。"""

    q_id: str
    kp_id: str
    type: QuestionType = "single_choice"
    stem: str
    options: list[dict[str, str]]  # 仅含 {"id": "A", "text": "..."}
    variant_assignment_id: Optional[str] = None

    @classmethod
    def from_question(
        cls,
        q: Question,
        variant_assignment_id: Optional[str] = None,
    ) -> "StudentQuestionView":
        return cls(
            q_id=q.q_id,
            kp_id=q.kp_id,
            type=q.type,
            stem=q.stem,
            options=[{"id": o.id, "text": o.text} for o in q.options],
            variant_assignment_id=variant_assignment_id,
        )


class ValidationResult(BaseModel):
    """Q2–Q7 确定性校验（及可选 LLM 自检）的返回结果。"""

    passed: bool
    failed_rules: list[str] = Field(default_factory=list)
    fix_hint: str = ""


# ---------------------------------------------------------------------------
# 4. 作答、判分与五段式讲解（A3）
# ---------------------------------------------------------------------------


class Attempt(BaseModel):
    attempt_id: str
    student_id: str
    class_id: str
    q_id: str
    answer: Literal["A", "B", "C", "D"]
    is_correct: bool
    latency_s: float = Field(ge=0.0)
    created_at: datetime
    variant_assignment_id: Optional[str] = None


class GradeResult(BaseModel):
    attempt: Attempt
    is_duplicate: bool = False
    correct_answer: Literal["A", "B", "C", "D"]


class Feedback(BaseModel):
    """仅答错时生成。引文校验重试 2 次仍失败时允许 evidence=None（降级模式）。"""

    feedback_id: str
    attempt_id: str
    misconception: str
    why_wrong: str = ""
    evidence: Optional[Anchor] = None
    contrast: str = ""
    hint: str
    degraded: bool = False
    instant_variant_q_id: Optional[str] = None


# ---------------------------------------------------------------------------
# 5. 错题生命周期、聚合、复盘与计划（A4）
# ---------------------------------------------------------------------------


class WrongEvent(BaseModel):
    at: datetime
    type: WrongEventType
    cycle_no: int = Field(ge=1)
    attempt_id: Optional[str] = None
    detail: str = ""


class WrongItemSource(BaseModel):
    attempt_id: str
    cycle_no: int = Field(ge=1)


class VariantAssignment(BaseModel):
    assignment_id: str
    wrong_id: str
    cycle_no: int = Field(ge=1)
    q_id: str
    kind: VariantKind
    consumed: bool = False


class WrongItem(BaseModel):
    wrong_id: str
    student_id: str
    class_id: str
    kp_id: str
    state: WrongState = "PENDING"
    cycle_no: int = Field(default=1, ge=1)
    sources: list[WrongItemSource] = Field(default_factory=list)
    variant_count: int = Field(default=0, ge=0)
    max_variants: int = Field(default=3, ge=1)
    first_wrong_at: datetime
    last_event_at: datetime
    resolved_at: Optional[datetime] = None
    resolved_by_attempt_id: Optional[str] = None
    events: list[WrongEvent] = Field(default_factory=list)


class SubmissionResponse(BaseModel):
    """学生提交作答后的统一返回结构（供 HTMX 局部模板直接渲染）。"""

    grade: GradeResult
    feedback: Optional[Feedback] = None
    wrong_item: Optional[WrongItem] = None
    next_variant: Optional[StudentQuestionView] = None


class PolicyConfig(BaseModel):
    """教学排序与会话上限配置（首版使用固定默认值，保留后续扩展口）。"""

    stubborn_weight: float = 3.0
    unresolved_weight: float = 2.0
    recent_weight: float = 1.0
    total_weight: float = 0.5
    session_max_questions: int = 20
    max_variants_per_cycle: int = 3


class ReviewRound(BaseModel):
    round: int = Field(ge=1)
    goal: str
    kp_ids: list[str] = Field(default_factory=list)
    wrong_ids: list[str] = Field(default_factory=list)
    count: int = Field(ge=0)


class ReviewPlan(BaseModel):
    plan_id: str
    student_id: str
    class_id: str
    rounds: list[ReviewRound] = Field(default_factory=list)
    estimate_min: int = Field(ge=0)


class ReviewReport(BaseModel):
    report_id: str
    student_id: str
    course_id: str
    class_id: str
    generated_at: datetime
    summary: dict
    weak_kps: list[dict] = Field(default_factory=list)
    narrative_md: str


# ---------------------------------------------------------------------------
# 6. 账号、班级与教师端聚合报告
# ---------------------------------------------------------------------------


class UserAccount(BaseModel):
    user_id: str
    username: str
    display_name: str
    role: Role


class Classroom(BaseModel):
    class_id: str
    course_id: str
    name: str
    teacher_id: str
    student_ids: list[str] = Field(default_factory=list)


class ClassReport(BaseModel):
    """教师端班级聚合报告：仅含聚合统计，严禁包含学生个人作答明细。"""

    class_report_id: str
    class_id: str
    course_id: str
    generated_at: datetime
    students: int = Field(ge=0)
    kp_weakness: list[dict] = Field(default_factory=list)
    item_quality: dict = Field(default_factory=dict)
    has_activity: bool = True

    @property
    def assessed_weakness(self) -> list[dict]:
        """Keep bank statistics for callers, but never rank a class with no attempts."""
        return self.kp_weakness if self.has_activity else []


# ---------------------------------------------------------------------------
# 7. 运行轨迹（Trace）
# ---------------------------------------------------------------------------


class TraceRecord(BaseModel):
    """单步 JSONL Trace 日志契约（对应《项目概述》§9.3）。"""

    run_id: str
    step: int = Field(ge=1)
    module: str
    input_hash: str
    prompt_version: str = ""
    output: dict = Field(default_factory=dict)
    validation: str = "ok"
    latency_ms: float = Field(default=0.0, ge=0.0)
    tokens: int = Field(default=0, ge=0)
    cost: float = Field(default=0.0, ge=0.0)
    created_at: datetime
