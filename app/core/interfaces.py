"""跨模块抽象接口（Protocol 定义）。

三人并行开发期间，所有跨目录调用必须依赖本文件的 Protocol 与 schemas.py，
禁止直接耦合其他成员尚未完成的内部实现细节。
"""

from __future__ import annotations

from typing import Literal, Optional, Protocol

from app.core.schemas import (
    Anchor,
    Attempt,
    ClassReport,
    Classroom,
    DocumentType,
    ExtractionMetrics,
    Feedback,
    GradeResult,
    KnowledgePoint,
    ParsedBlock,
    ParseReport,
    PolicyConfig,
    Question,
    ReviewPlan,
    ReviewReport,
    Role,
    SectionChunk,
    SubmissionResponse,
    TraceRecord,
    UserAccount,
    ValidationResult,
    VariantAxis,
    VariantAssignment,
    WrongEvent,
    WrongItem,
)


# ---------------------------------------------------------------------------
# 公共底座接口（成员乙负责实现，甲/丙调用）
# ---------------------------------------------------------------------------


class LLMClient(Protocol):
    """统一模型调用接口（DeepSeek JSON 模式，内置超时重试 1 次、Mock 模式与 Trace）。"""

    def generate_json(
        self,
        *,
        module: Literal["A1", "A2", "A2_check", "A3", "A4"],
        prompt_version: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
        run_id: Optional[str] = None,
    ) -> dict:
        ...


class TraceLogger(Protocol):
    """JSONL 运行轨迹记录器。"""

    def log(self, record: TraceRecord) -> None:
        ...


class AuthService(Protocol):
    """账号与对象级权限检查服务（未登录跳登录，角色错 403，越权资源 404）。"""

    def assert_role(self, user: UserAccount, required_role: Role) -> None:
        ...

    def get_authorized_class(self, user: UserAccount, class_id: str) -> Classroom:
        ...

    def assert_student_question_access(
        self,
        user: UserAccount,
        class_id: str,
        q_id: str,
    ) -> Question:
        ...


# ---------------------------------------------------------------------------
# 解析、锚点与 A1 接口（成员甲负责实现，乙/丙调用）
# ---------------------------------------------------------------------------


class AnchorLocator(Protocol):
    """三级引文定位器（exact -> normalized -> fuzzy），全员共用。"""

    def locate_quote(
        self,
        quote: str,
        blocks: list[ParsedBlock],
        *,
        fuzzy_threshold: float = 0.85,
    ) -> Optional[Anchor]:
        ...


class DocumentParser(Protocol):
    """统一课件解析器（支持 PPTX 与有文字层的 PDF）。"""

    def parse_document(
        self,
        file_path: str,
        file_type: DocumentType,
        document_id: str,
    ) -> tuple[list[SectionChunk], ParseReport]:
        ...


class DocumentBlockStore(Protocol):
    """原文块查询接口：供 A2 出题与 A3 讲解读取原文（严禁只喂 summary）。"""

    def load_source_blocks(
        self,
        document_id: str,
        pages: list[int],
    ) -> list[ParsedBlock]:
        ...


class KnowledgeExtractor(Protocol):
    """A1 知识点抽取模块。"""

    def extract_knowledge_points(
        self,
        chunks: list[SectionChunk],
        *,
        course_id: str,
        class_id: str,
        llm: LLMClient,
        locator: AnchorLocator,
    ) -> tuple[list[KnowledgePoint], ExtractionMetrics]:
        ...


# ---------------------------------------------------------------------------
# A2 出题与校验接口（成员乙负责实现，甲的 Worker 与丙的 A4 调用）
# ---------------------------------------------------------------------------


class QuestionValidator(Protocol):
    """题目确定性校验器（Q2–Q7）与可选 LLM 自检。"""

    def validate_question(
        self,
        question: Question,
        kp: KnowledgePoint,
        source_blocks: list[ParsedBlock],
        existing_stems: list[str],
        *,
        locator: AnchorLocator,
        enable_llm_check: bool = False,
        llm: Optional[LLMClient] = None,
    ) -> ValidationResult:
        ...


class QuestionAuthor(Protocol):
    """A2 批量出题与变式生成模块。"""

    def generate_questions_for_kp(
        self,
        kp: KnowledgePoint,
        source_blocks: list[ParsedBlock],
        *,
        n: int = 3,
        llm: LLMClient,
        locator: AnchorLocator,
        run_id: Optional[str] = None,
    ) -> list[Question]:
        """批量出题，校验失败最多重试 2 次，仍失败标为 needs_review。"""
        ...

    def generate_variant(
        self,
        kp: KnowledgePoint,
        source_blocks: list[ParsedBlock],
        original_question: Question,
        target_axis: VariantAxis,
        seen_stems: list[str],
        *,
        llm: LLMClient,
        locator: AnchorLocator,
        run_id: Optional[str] = None,
    ) -> Optional[Question]:
        """生成同 KP 保真变式，最多重试 2 次；仍失败返回 None 供 A4 迁入 BLOCKED。"""
        ...


# ---------------------------------------------------------------------------
# A3 判分与讲解 + A4 错题生命周期与聚合接口（成员丙负责实现）
# ---------------------------------------------------------------------------


class GraderService(Protocol):
    """A3 判分与五段式讲解模块。"""

    def grade_attempt(
        self,
        *,
        attempt_id: str,
        student_id: str,
        class_id: str,
        question: Question,
        selected_option: Literal["A", "B", "C", "D"],
        latency_s: float,
        variant_assignment_id: Optional[str] = None,
    ) -> GradeResult:
        ...

    def generate_feedback(
        self,
        *,
        attempt: Attempt,
        question: Question,
        source_blocks: list[ParsedBlock],
        llm: LLMClient,
        locator: AnchorLocator,
    ) -> Feedback:
        """仅答错时调用；引文校验最多重试 2 次，仍失败则降级为 misconception + hint。"""
        ...


class WrongFSM(Protocol):
    """A4 错题生命周期状态机（纯函数，无 IO / 无 LLM，严格覆盖 T1–T8）。"""

    def apply_attempt_transition(
        self,
        *,
        wrong_item: Optional[WrongItem],
        attempt: Attempt,
        question: Question,
        assignment: Optional[VariantAssignment],
    ) -> tuple[WrongItem, WrongEvent]:
        ...

    def mark_blocked(
        self,
        *,
        wrong_item: WrongItem,
        reason: str,
    ) -> tuple[WrongItem, WrongEvent]:
        """T7：变式生成重试耗尽后迁入 BLOCKED。"""
        ...


class SubmissionOrchestrator(Protocol):
    """在线学习提交总编排（事务内判分+状态机，事务外调讲解与变式生成）。"""

    def handle_submission(
        self,
        *,
        attempt_id: str,
        student_id: str,
        class_id: str,
        q_id: str,
        selected_option: Literal["A", "B", "C", "D"],
        latency_s: float,
        variant_assignment_id: Optional[str] = None,
        publication_version: int = 0,
    ) -> SubmissionResponse:
        ...


    def complete_followup(self, *, attempt_id: str, student_id: str,
                          class_id: str, revisit: bool = False,
                          intent: str = "auto") -> SubmissionResponse:
        ...


class ReviewAndReportService(Protocol):
    """A4 聚合、个人复盘与教师端班级报告服务（甲的教师端直接调用 build_class_report）。"""

    def build_student_review(
        self,
        *,
        student_id: str,
        class_id: str,
        policy: Optional[PolicyConfig] = None,
        llm: Optional[LLMClient] = None,
    ) -> tuple[Optional[ReviewReport], Optional[ReviewPlan]]:
        ...

    def build_class_report(
        self,
        *,
        class_id: str,
        policy: Optional[PolicyConfig] = None,
    ) -> ClassReport:
        ...
