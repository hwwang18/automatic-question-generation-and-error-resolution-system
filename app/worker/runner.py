"""[成员甲] 独立后台建库进程：拉取 queued 任务 -> 解析 -> A1 -> A2 -> 事务开放。

设计要点（对应《项目概述》§12.3 与《协作文档》第 3、9 条）：
1. 启动时自动把遗留的 status='running' 任务标为 'interrupted'，支持教师重试；
2. 模型调用（A1 抽取、A2 并发出题）全部在数据库写事务外执行，避免 SQLite 锁表；
3. A2 出题使用 ThreadPoolExecutor 并发（默认 6 路），且只对 status='active' 的 KP 出题；
4. 全部完成后通过 BuildJobStore.commit_build_results 一次性原子落库并开放合格题目；
5. 通过 BuildJobStore Protocol 与 Django ORM 解耦，等乙交付 models.py 后仅需挂载适配器。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import hashlib
import os
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import replace
import signal
import time
from typing import Optional, Protocol

from app.core.validator import normalize
from app.modules.author import DefaultQuestionAuthor
from app.core.anchors import DefaultAnchorLocator
from app.core.interfaces import (
    AnchorLocator,
    DocumentParser,
    KnowledgeExtractor,
    LLMClient,
    QuestionAuthor,
)
from app.core.schemas import (
    BuildJob,
    BuildJobStatus,
    DocumentType,
    ExtractionMetrics,
    KnowledgePoint,
    ParsedBlock,
    ParseReport,
    Question,
)
from app.modules.extractor import DefaultKnowledgeExtractor
from app.parsers.doctree import DefaultDocumentParser

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BuildJobTask:
    """Worker 拉取到的待执行建库任务载荷。"""

    job_id: str
    document_id: str
    class_id: str
    course_id: str
    file_path: str
    file_type: DocumentType
    course_name: str = ""
    questions_per_kp: int = 3
    run_token: str = ""


class BuildJobStore(Protocol):
    """建库任务持久化仓储接口（由 Django ORM 适配器或内存测试实现）。"""

    def mark_stale_running_jobs_interrupted(self) -> int:
        """Worker 启动时将遗留的 running 任务标为 interrupted，返回受影响数量。"""
        ...

    def claim_next_queued_job(self) -> Optional[BuildJobTask]:
        """原子认领一条 queued 任务并置为 running；无任务返回 None。"""
        ...

    def update_job_progress(
        self,
        job_id: str,
        *,
        status: BuildJobStatus,
        progress_stage: str,
        error_message: str = "",
        run_token: str = "",
        diagnostics: Optional[dict] = None,
    ) -> None:
        ...

    def save_parsed_blocks(
        self,
        document_id: str,
        blocks: list[ParsedBlock],
        parse_report: ParseReport,
        *, job_id: str, run_token: str,
    ) -> None:
        ...

    def commit_build_results(
        self,
        *,
        job_id: str,
        document_id: str,
        kps: list[KnowledgePoint],
        questions: list[Question],
        metrics: ExtractionMetrics,
        run_token: str,
    ) -> None:
        """在单个数据库事务内写入 KP、题目并置任务为 succeeded（须保证重试幂等）。"""
        ...


class InMemoryBuildJobStore:
    """内存版 BuildJobStore，用于无数据库依赖的独立测试与本地演练。"""

    def __init__(self) -> None:
        self.jobs: dict[str, BuildJob] = {}
        self.tasks: dict[str, BuildJobTask] = {}
        self.blocks_by_doc: dict[str, list[ParsedBlock]] = {}
        self.parse_reports: dict[str, ParseReport] = {}
        self.kps_by_doc: dict[str, list[KnowledgePoint]] = {}
        self.questions_by_doc: dict[str, list[Question]] = {}
        self.metrics_by_job: dict[str, ExtractionMetrics] = {}

    def enqueue(self, task: BuildJobTask, *, initial_status: BuildJobStatus = "queued") -> BuildJob:
        now = datetime.now(timezone.utc)
        job = BuildJob(
            job_id=task.job_id,
            document_id=task.document_id,
            class_id=task.class_id,
            course_id=task.course_id,
            file_type=task.file_type,
            status=initial_status,
            progress_stage=initial_status,
            created_at=now,
            updated_at=now,
        )
        self.jobs[task.job_id] = job
        self.tasks[task.job_id] = task
        return job

    def retry(self, job_id: str) -> BuildJob:
        job = self.jobs[job_id]
        if job.retry_count >= 3:
            raise ValueError("人工重试已达上限")
        if job.status not in ("failed", "interrupted"):
            raise ValueError(f"当前状态 {job.status} 不允许重试")
        job.status = "queued"
        job.progress_stage = "queued"
        job.error_message = ""
        job.run_token = ""
        job.retry_count += 1
        job.updated_at = datetime.now(timezone.utc)
        return job

    def mark_stale_running_jobs_interrupted(self) -> int:
        count = 0
        now = datetime.now(timezone.utc)
        for job in self.jobs.values():
            if job.status == "running":
                job.status = "interrupted"
                job.progress_stage = "interrupted"
                job.error_message = "建库进程意外中断，请点击重试"
                job.updated_at = now
                count += 1
        return count

    def claim_next_queued_job(self) -> Optional[BuildJobTask]:
        now = datetime.now(timezone.utc)
        for job_id, job in self.jobs.items():
            if job.status == "queued":
                job.status = "running"
                job.progress_stage = "parsing"
                job.run_token = uuid.uuid4().hex
                previous = job.diagnostics or {}
                history = list(previous.get("history", []))
                snapshot = {k: v for k, v in previous.items() if k != "history"}
                if snapshot:
                    history.append(snapshot)
                job.diagnostics = {"history": history}
                job.updated_at = now
                return replace(self.tasks[job_id], run_token=job.run_token)
        return None

    def update_job_progress(
        self,
        job_id: str,
        *,
        status: BuildJobStatus,
        progress_stage: str,
        error_message: str = "",
        run_token: str = "",
        diagnostics: Optional[dict] = None,
    ) -> None:
        job = self.jobs[job_id]
        if job.status != "running" or job.run_token != run_token:
            raise StaleBuildRun(job_id)
        if diagnostics is not None:
            job.diagnostics.update(diagnostics)
        job.status = status
        job.progress_stage = progress_stage
        job.error_message = error_message
        job.updated_at = datetime.now(timezone.utc)

    def save_parsed_blocks(
        self,
        document_id: str,
        blocks: list[ParsedBlock],
        parse_report: ParseReport,
        *, job_id: str, run_token: str,
    ) -> None:
        job = self.jobs[job_id]
        if job.status != "running" or job.run_token != run_token:
            raise StaleBuildRun(job_id)
        self.blocks_by_doc[document_id] = list(blocks)
        self.parse_reports[document_id] = parse_report

    def commit_build_results(
        self,
        *,
        job_id: str,
        document_id: str,
        kps: list[KnowledgePoint],
        questions: list[Question],
        metrics: ExtractionMetrics,
        run_token: str,
    ) -> None:
        job = self.jobs[job_id]
        if job.status != "running" or job.run_token != run_token:
            raise StaleBuildRun(job_id)
        # 幂等覆盖同 document_id 的建库产出，避免重试产生重复题目
        self.kps_by_doc[document_id] = list(kps)
        self.questions_by_doc[document_id] = list(questions)
        self.metrics_by_job[job_id] = metrics

        job = self.jobs[job_id]
        job.kp_count = len(kps)
        job.active_question_count = sum(1 for q in questions if q.status == "active")
        job.needs_review_count = sum(1 for q in questions if q.status == "needs_review")
        job.status = "succeeded"
        job.progress_stage = "succeeded"
        job.error_message = ""
        job.updated_at = datetime.now(timezone.utc)


def _select_blocks_for_kp(kp: KnowledgePoint, all_blocks: list[ParsedBlock]) -> list[ParsedBlock]:
    """根据 KP 的出处页码选取对应原文块（A2 必须喂原文块，不能只喂 summary）。"""
    pages = {a.page for a in kp.sources} | set(kp.also_on_pages)
    selected = [b for b in all_blocks if b.page in pages]
    return selected or all_blocks[:3]


class StaleBuildRun(RuntimeError):
    """执行代号已失效，禁止旧执行写入。"""


class CourseBuildWorker:
    """独立建库编排 Worker：解析 -> A1 -> A2（并发）-> 原子落库开放。"""

    def __init__(
        self,
        *,
        store: BuildJobStore,
        llm: LLMClient,
        author: QuestionAuthor,
        parser: Optional[DocumentParser] = None,
        locator: Optional[AnchorLocator] = None,
        extractor: Optional[KnowledgeExtractor] = None,
        max_workers: int = 6,
    ) -> None:
        self.store = store
        self.llm = llm
        self.author = author
        self.parser = parser or DefaultDocumentParser()
        self.locator = locator or DefaultAnchorLocator()
        self.extractor = extractor or DefaultKnowledgeExtractor(max_workers=max_workers)
        self.max_workers = max_workers
        self._stop_requested = False

    def recover_interrupted_jobs(self) -> int:
        recovered = self.store.mark_stale_running_jobs_interrupted()
        if recovered:
            logger.warning("检测到 %d 个遗留处理中任务，已标记为 interrupted", recovered)
        return recovered

    def _generate_questions_concurrently(
        self,
        kps: list[KnowledgePoint],
        all_blocks: list[ParsedBlock],
        questions_per_kp: int,
        run_id: str = "",
    ) -> list[Question]:
        active_kps = [kp for kp in kps if kp.status == "active"]
        if not active_kps:
            return []

        def _author_one(kp: KnowledgePoint) -> list[Question]:
            src_blocks = _select_blocks_for_kp(kp, all_blocks)
            return self.author.generate_questions_for_kp(
                kp,
                src_blocks,
                n=questions_per_kp,
                run_id=f"{run_id}_{kp.kp_id}" if run_id else None,
                llm=self.llm,
                locator=self.locator,
            )

        if self.max_workers > 1 and len(active_kps) > 1:
            with ThreadPoolExecutor(max_workers=min(self.max_workers, len(active_kps))) as pool:
                nested = list(pool.map(_author_one, active_kps))
        else:
            nested = [_author_one(kp) for kp in active_kps]

        seen = set()
        result = []
        for q in sorted((q for group in nested for q in group), key=lambda q: q.status != "active"):
            key = normalize(q.stem)
            if key and key not in seen:
                seen.add(key)
                result.append(q)
        return result

    def process_task(self, task: BuildJobTask) -> None:
        """执行单个建库任务；任何异常都会记录到任务状态而不导致进程崩溃。"""
        stage = "parsing"
        run_id = f"{task.job_id}_{task.run_token[:12]}"
        try:
            # 阶段 1：文档解析
            self.store.update_job_progress(
                task.job_id, status="running", progress_stage="parsing", run_token=task.run_token
            )
            chunks, parse_report = self.parser.parse_document(
                task.file_path, task.file_type, task.document_id
            )
            self.store.update_job_progress(task.job_id, status="running", progress_stage="parsing", run_token=task.run_token, diagnostics={"run_id": run_id, "parse": parse_report.model_dump(mode="json")})
            all_blocks = [b for c in chunks for b in c.blocks]
            if not all_blocks:
                raise RuntimeError("课件中未提取到有效文本块（可能是纯图/扫描件）")
            self.store.save_parsed_blocks(task.document_id, all_blocks, parse_report, job_id=task.job_id, run_token=task.run_token)

            stage = "extracting"
            # 阶段 2：A1 知识点抽取（写事务外执行）
            self.store.update_job_progress(
                task.job_id, status="running", progress_stage="extracting", run_token=task.run_token
            )
            if isinstance(self.extractor, DefaultKnowledgeExtractor):
                self.extractor.run_id = run_id
            kps, metrics = self.extractor.extract_knowledge_points(
                chunks,
                course_id=task.course_id,
                class_id=task.class_id,
                llm=self.llm,
                locator=self.locator,
            )
            self.store.update_job_progress(task.job_id, status="running", progress_stage="extracting", run_token=task.run_token, diagnostics={"extraction": metrics.model_dump(mode="json"), "active_kps": sum(kp.status == "active" for kp in kps)})
            if not any(kp.status == "active" for kp in kps):
                raise RuntimeError("A1 未抽取出可用（exact/normalized）知识点，无法继续出题")

            stage = "authoring"
            # 阶段 3：A2 并发批量出题（写事务外执行）
            self.store.update_job_progress(
                task.job_id, status="running", progress_stage="authoring", run_token=task.run_token
            )
            questions = self._generate_questions_concurrently(
                kps, all_blocks, task.questions_per_kp, run_id
            )
            self.store.update_job_progress(task.job_id, status="running", progress_stage="authoring", run_token=task.run_token, diagnostics={"authoring": {"active": sum(q.status == "active" for q in questions), "needs_review": sum(q.status == "needs_review" for q in questions), "candidates": [q.model_dump(mode="json") for q in questions if q.status == "needs_review"]}})
            if not any(q.status == "active" for q in questions):
                raise RuntimeError("A2 未生成通过自动校验的可投放题目，请检查课件质量或抽检日志")

            stage = "committing"
            # 阶段 4：原子提交并开放合格题目
            self.store.update_job_progress(
                task.job_id, status="running", progress_stage="committing", run_token=task.run_token
            )
            self.store.commit_build_results(
                job_id=task.job_id,
                document_id=task.document_id,
                kps=kps,
                questions=questions,
                metrics=metrics,
                run_token=task.run_token,
            )
        except StaleBuildRun:
            logger.warning("建库任务 %s 执行代号失效", task.job_id)
        except Exception as exc:
            logger.exception("建库任务 %s 失败: %s", task.job_id, exc)
            try:
                self.store.update_job_progress(
                    task.job_id, status="failed", progress_stage="failed",
                    error_message=str(exc), run_token=task.run_token,
                    diagnostics={"failure": {"stage": stage, "message": str(exc)}},
                )
            except StaleBuildRun:
                logger.warning("建库任务 %s 已被重新认领，忽略旧失败", task.job_id)

    def run_once(self) -> bool:
        """尝试认领并执行 1 个待处理任务；执行了返回 True，无任务返回 False。"""
        task = self.store.claim_next_queued_job()
        if task is None:
            return False
        self.process_task(task)
        return True

    def request_stop(self) -> None:
        self._stop_requested = True

    def run_forever(self, *, poll_interval_s: float = 1.5) -> None:
        """常驻轮询模式（供 systemd 托管运行）。"""
        self.recover_interrupted_jobs()

        def _handle_signal(signum, _frame):
            logger.info("收到退出信号 %s，等待当前任务结束后退出", signum)
            self.request_stop()

        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

        while not self._stop_requested:
            did_work = self.run_once()
            if not did_work:
                time.sleep(poll_interval_s)


# ---------------------------------------------------------------------------
# Django ORM 适配器与命令行启动入口（python -m app.worker.runner）
# ---------------------------------------------------------------------------


def _scoped_id(kind: str, document_id: str, local_id: str) -> str:
    payload = f"{len(document_id)}:{document_id}{local_id}".encode("utf-8")
    return f"{kind}_{hashlib.sha256(payload).hexdigest()[:60]}"


class DjangoBuildJobStore:
    """基于 Django ORM 的建库任务仓储实现（与 app/db/models.py 完整对接）。"""

    def mark_stale_running_jobs_interrupted(self) -> int:
        from app.db import models as db

        return db.BuildJob.objects.filter(status=db.BuildJobStatus.RUNNING).update(
            status=db.BuildJobStatus.INTERRUPTED,
            progress_stage="interrupted",
            error_message="建库进程意外中断，请点击重试",
            run_token="",
        )

    def claim_next_queued_job(self) -> Optional[BuildJobTask]:
        from django.db import transaction
        from app.db import models as db

        for _ in range(4):
            row = (db.BuildJob.objects.select_related("document", "course")
                   .filter(status=db.BuildJobStatus.QUEUED).order_by("created_at").first())
            if row is None:
                return None
            token = uuid.uuid4().hex
            previous = row.diagnostics or {}
            history = list(previous.get("history", []))
            snapshot = {k: v for k, v in previous.items() if k != "history"}
            if snapshot:
                history.append(snapshot)
            claimed = db.BuildJob.objects.filter(pk=row.pk, status=db.BuildJobStatus.QUEUED).update(
                status=db.BuildJobStatus.RUNNING, progress_stage="parsing", error_message="",
                run_token=token, updated_at=datetime.now(timezone.utc),
                diagnostics={"history": history, "started_at": datetime.now(timezone.utc).isoformat()})
            if claimed:
                return BuildJobTask(job_id=row.pk, document_id=row.document_id,
                    class_id=row.classroom_id, course_id=row.course_id,
                    file_path=row.document.stored_path, file_type=row.document.file_type,
                    course_name=row.course.name, run_token=token)
        return None

    def update_job_progress(
        self,
        job_id: str,
        *,
        status: BuildJobStatus,
        progress_stage: str,
        error_message: str = "",
        run_token: str = "",
        diagnostics: Optional[dict] = None,
    ) -> None:
        from app.db import models as db

        from django.db import transaction
        with transaction.atomic():
            rows = db.BuildJob.objects.filter(pk=job_id, status="running", run_token=run_token)
            # 条件更新先取得写锁，诊断合并与状态转换保持同一事务。
            if not rows.update(progress_stage=progress_stage):
                raise StaleBuildRun(job_id)
            job = rows.get()
            merged = dict(job.diagnostics or {})
            if diagnostics:
                merged.update(diagnostics)
            rows.update(status=status, error_message=error_message, diagnostics=merged,
                        updated_at=datetime.now(timezone.utc))

    def save_parsed_blocks(
        self,
        document_id: str,
        blocks: list[ParsedBlock],
        parse_report: ParseReport,
        *, job_id: str, run_token: str,
    ) -> None:
        from django.db import transaction
        from app.db import models as db

        with transaction.atomic():
            if not db.BuildJob.objects.filter(pk=job_id, status="running", run_token=run_token).update(progress_stage="parsing"):
                raise StaleBuildRun(job_id)
            db.Document.objects.filter(pk=document_id).update(
                page_count=parse_report.total_pages
            )
            db.DocumentBlock.objects.filter(document_id=document_id).delete()
            db.DocumentBlock.objects.bulk_create(
                [
                    db.DocumentBlock(
                        document_id=document_id,
                        page=blk.page,
                        block_id=blk.block_id,
                        section_path=blk.section_path[:255],
                        raw_text=blk.raw_text,
                        norm_text=blk.norm_text,
                        index_map=blk.index_map,
                    )
                    for blk in blocks
                ]
            )

    def commit_build_results(
        self,
        *,
        job_id: str,
        document_id: str,
        kps: list[KnowledgePoint],
        questions: list[Question],
        metrics: ExtractionMetrics,
        run_token: str,
    ) -> None:
        from django.db import transaction
        from app.db import models as db

        # 为 KP 与题目 ID 加上 document_id 前缀，避免不同课件/班级主键冲突，且同任务重试幂等
        kp_id_map: dict[str, str] = {}
        with transaction.atomic():
            if not db.BuildJob.objects.filter(pk=job_id, status="running", run_token=run_token).update(progress_stage="committing"):
                raise StaleBuildRun(job_id)
            for kp in kps:
                scoped_kp_id = _scoped_id("kp", document_id, kp.kp_id)
                kp_id_map[kp.kp_id] = scoped_kp_id
                db.KnowledgePoint.objects.update_or_create(
                    kp_id=scoped_kp_id,
                    defaults={
                        "course_id": kp.course_id,
                        "classroom_id": kp.class_id,
                        "title": kp.title[:255],
                        "summary": kp.summary,
                        "sources": [a.model_dump() for a in kp.sources],
                        "primary": kp.primary,
                        "also_on_pages": kp.also_on_pages,
                        "kind": kp.kind or "",
                        "difficulty": kp.difficulty,
                        "prerequisites": kp.prerequisites,
                        "confidence": kp.confidence,
                        "status": kp.status,
                    },
                )

            active_q_count = 0
            needs_review_count = 0
            for q in questions:
                scoped_kp_id = kp_id_map.get(q.kp_id, q.kp_id)
                q_row, _ = db.Question.objects.update_or_create(
                    q_id=_scoped_id("q", document_id, q.q_id),
                    defaults={
                        "kp_id": scoped_kp_id,
                        "type": q.type,
                        "stem": q.stem,
                        "answer": q.answer,
                        "evidence": q.evidence.model_dump(),
                        "variant_of_id": _scoped_id("q", document_id, q.variant_of) if q.variant_of else None,
                        "variant_axis": q.variant_axis or "",
                        "difficulty": q.difficulty,
                        "status": q.status,
                    },
                )
                db.QuestionOption.objects.filter(question=q_row).delete()
                db.QuestionOption.objects.bulk_create(
                    [
                        db.QuestionOption(
                            question=q_row,
                            option_id=opt.id,
                            text=opt.text,
                            why_wrong=opt.why_wrong or "",
                            order=idx,
                        )
                        for idx, opt in enumerate(q.options)
                    ]
                )
                if q.status == "active":
                    active_q_count += 1
                elif q.status == "needs_review":
                    needs_review_count += 1

            db.BuildJob.objects.filter(pk=job_id, status="running", run_token=run_token).update(
                status=db.BuildJobStatus.SUCCEEDED, updated_at=datetime.now(timezone.utc),
                progress_stage="succeeded",
                kp_count=len(kps),
                active_question_count=active_q_count,
                needs_review_count=needs_review_count,
                error_message="",
            )


def build_default_worker(
    *,
    llm: Optional[LLMClient] = None,
    max_workers: Optional[int] = None,
) -> CourseBuildWorker:
    """装配连接真实 Django ORM、DeepSeek/Mock LLM 与 A2 Author 的生产 Worker。"""
    import os

    from app.core.llm import build_llm_client, build_trace

    workers = max_workers or int(os.environ.get("BUILD_WORKER_MAX_CONCURRENCY", "6"))
    trace = build_trace()
    client = llm or build_llm_client(trace=trace)
    author = DefaultQuestionAuthor(trace=trace)
    return CourseBuildWorker(
        store=DjangoBuildJobStore(),
        llm=client,
        author=author,
        max_workers=workers,
    )


@contextmanager
def worker_instance_lock():
    """同一主机同一数据库只允许一个 Worker，锁在进程退出时释放。"""
    from django.conf import settings
    import hashlib
    identity = str(settings.DATABASES["default"].get("NAME", "default"))
    name = hashlib.sha256(identity.encode()).hexdigest()[:24]
    path = os.path.join(tempfile.gettempdir(), f"course-build-{name}.lock")
    with open(path, "a+b") as handle:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            handle.write(b"0")
            handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError("已有建库 Worker 正在运行") from exc
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError("已有建库 Worker 正在运行") from exc
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def main() -> None:
    import argparse
    import os
    import django

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    django.setup()

    parser = argparse.ArgumentParser(description="课件自动建库后台 Worker")
    parser.add_argument("--once", action="store_true", help="仅消费一条排队任务后退出")
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=float(os.environ.get("BUILD_WORKER_POLL_INTERVAL", "1.5")),
    )
    args = parser.parse_args()

    with worker_instance_lock():
        worker = build_default_worker()
        if args.once:
            worker.recover_interrupted_jobs()
            worker.run_once()
        else:
            worker.run_forever(poll_interval_s=args.poll_interval)


if __name__ == "__main__":
    main()
