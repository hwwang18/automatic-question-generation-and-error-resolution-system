"""[成员甲] 独立后台建库进程：拉取 queued 任务 -> 解析 -> A1 -> A2 -> 事务开放。

设计要点（对应《项目概述》§12.3 与《协作文档》第 3、9 条）：
1. 启动时自动把遗留的 status='running' 任务标为 'interrupted'，支持教师重试；
2. 模型调用（A1 抽取、A2 并发出题）全部在数据库写事务外执行，避免 SQLite 锁表；
3. A2 出题使用 ThreadPoolExecutor 并发（默认 6 路），且只对 status='active' 的 KP 出题；
4. 全部完成后通过 BuildJobStore.commit_build_results 一次性原子落库并开放合格题目；
5. 通过 BuildJobStore Protocol 与 Django ORM 解耦，等乙交付 models.py 后仅需挂载适配器。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import hashlib
import os
import tempfile
import threading
import uuid
from contextlib import contextmanager
from dataclasses import replace
import signal
import time
from typing import Callable, Optional, Protocol

from app.core.fingerprints import canonical_text, fingerprint
from app.core.llm import GuardedClient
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
    ) -> tuple[int, int]:
        """在单个数据库事务内写入 KP、题目并置任务为 succeeded（须保证重试幂等）。

        返回（开放题数, 待复核题数）：以提交阶段经过同班重复/冲突判定后的最终状态为准，
        供完成日志与任务计数保持一致。
        """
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
        self.executions: dict[str, dict] = {}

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
        now = datetime.now(timezone.utc)
        count = 0
        for job in self.jobs.values():
            if job.status == "running":
                for execution in self.executions.values():
                    if execution["job_id"] == job.job_id and execution["status"] == "running":
                        execution["status"] = "interrupted"
                        execution["finished_at"] = now
                        execution["failure_stage"] = "interrupted"
                        execution["failure_message"] = "建库进程意外中断，请点击重试"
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
                run_id = f"{job_id}_{job.run_token[:12]}"
                self.executions[run_id] = {
                    "run_id": run_id, "job_id": job_id, "run_token": job.run_token,
                    "status": "running", "target_question_count": 0, "diagnostics": {},
                    "failure_stage": "", "failure_message": "",
                    "started_at": now, "finished_at": None,
                }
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
        for execution in self.executions.values():
            if execution["job_id"] != job_id or execution["run_token"] != run_token:
                continue
            if diagnostics is not None:
                execution["diagnostics"].update(diagnostics)
                if "target_question_count" in diagnostics:
                    execution["target_question_count"] = int(diagnostics["target_question_count"] or 0)
            if status == "failed":
                failure = (diagnostics or {}).get("failure") or execution["diagnostics"].get("failure") or {}
                execution.update(
                    status="failed", finished_at=datetime.now(timezone.utc),
                    failure_stage=failure.get("stage", ""),
                    failure_message=failure.get("message", "") or error_message,
                )
            elif status == "succeeded":
                execution.update(status="succeeded", finished_at=datetime.now(timezone.utc),
                                 failure_stage="", failure_message="")
            elif status == "interrupted":
                execution.update(status="interrupted", finished_at=datetime.now(timezone.utc),
                                 failure_stage="interrupted",
                                 failure_message=error_message or "建库进程意外中断，请点击重试")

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
    ) -> tuple[int, int]:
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
        for execution in self.executions.values():
            if execution["job_id"] == job_id and execution["run_token"] == run_token:
                execution.update(status="succeeded", finished_at=datetime.now(timezone.utc),
                                 failure_stage="", failure_message="")
        return job.active_question_count, job.needs_review_count


def _select_blocks_for_kp(kp: KnowledgePoint, all_blocks: list[ParsedBlock]) -> list[ParsedBlock]:
    """根据 KP 的出处页码选取对应原文块（A2 必须喂原文块，不能只喂 summary）。"""
    pages = {a.page for a in kp.sources} | set(kp.also_on_pages)
    selected = [b for b in all_blocks if b.page in pages]
    return selected or all_blocks[:3]


class StaleBuildRun(RuntimeError):
    """执行代号已失效，禁止旧执行写入。"""


def _build_client(client, task):
    def check():
        from app.db import models as db

        from django.db import close_old_connections, connection

        # 并发出题线程只做短查询，不在模型等待期间持有空闲连接。
        try:
            active = db.BuildJob.objects.filter(
                pk=task.job_id, run_token=task.run_token, status="running",
                document_id=task.document_id, document__publication_enabled=True,
            ).exists()
        finally:
            if not connection.in_atomic_block:
                close_old_connections()
        if not active:
            raise StaleBuildRun(task.job_id)

    return GuardedClient(client, check)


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
        on_progress: Optional[Callable[[int, int], None]] = None,
        client=None,
        decisions=None,
    ) -> list[Question]:
        active_kps = [kp for kp in kps if kp.status == "active"]
        if not active_kps:
            return []

        total = len(active_kps)
        if on_progress is not None:
            on_progress(0, total)

        def _author_one(kp: KnowledgePoint) -> list[Question]:
            src_blocks = _select_blocks_for_kp(kp, all_blocks)
            return self.author.generate_questions_for_kp(
                kp,
                src_blocks,
                n=questions_per_kp,
                run_id=f"{run_id}_{kp.kp_id}" if run_id else None,
                llm=self.llm if client is None else client,
                locator=self.locator,
                **({"decisions": decisions} if type(self.author) is DefaultQuestionAuthor else {}),
            )

        if self.max_workers > 1 and total > 1:
            nested: list[list[Question]] = [[] for _ in range(total)]
            done = 0
            lock = threading.Lock()
            with ThreadPoolExecutor(max_workers=min(self.max_workers, total)) as pool:
                future_to_idx = {
                    pool.submit(_author_one, kp): idx
                    for idx, kp in enumerate(active_kps)
                }
                for future in as_completed(future_to_idx):
                    idx = future_to_idx[future]
                    nested[idx] = future.result()
                    if on_progress is not None:
                        with lock:
                            done += 1
                            current = done
                        on_progress(current, total)
        else:
            nested = []
            for idx, kp in enumerate(active_kps, 1):
                nested.append(_author_one(kp))
                if on_progress is not None:
                    on_progress(idx, total)

        seen = set()
        result = []
        for q in sorted((q for group in nested for q in group), key=lambda q: q.status != "active"):
            key = fingerprint(q.stem)
            if key not in seen:
                seen.add(key)
                result.append(q)
            elif decisions is not None:
                decisions.append({"candidate_id": q.q_id, "kp_id": q.kp_id,
                                  "stage": "batch_dedup", "reason": "duplicate_in_batch"})
        return result

    def process_task(self, task: BuildJobTask) -> None:
        """执行单个建库任务；任何异常都会记录到任务状态而不导致进程崩溃。"""
        stage = "parsing"
        run_id = f"{task.job_id}_{task.run_token[:12]}"
        decisions = []
        t0 = time.monotonic()
        logger.info(
            "开始建库任务 job=%s doc=%s type=%s file=%s",
            task.job_id,
            task.document_id,
            task.file_type,
            os.path.basename(task.file_path),
        )
        try:
            # 阶段 1：文档解析
            self.store.update_job_progress(
                task.job_id, status="running", progress_stage="parsing", run_token=task.run_token,
                diagnostics={"run_id": run_id, "document_id": task.document_id},
            )
            parse_options = {}
            if isinstance(self.parser, DefaultDocumentParser) and isinstance(self.store, DjangoBuildJobStore):
                from app.db import models as db

                def cancelled():
                    return not db.BuildJob.objects.filter(
                        pk=task.job_id, status="running", run_token=task.run_token,
                        document__publication_enabled=True,
                    ).exists()

                parse_options["cancelled"] = cancelled
            chunks, parse_report = self.parser.parse_document(
                task.file_path, task.file_type, task.document_id, **parse_options
            )
            self.store.update_job_progress(task.job_id, status="running", progress_stage="parsing", run_token=task.run_token, diagnostics={"run_id": run_id, "parse": parse_report.model_dump(mode="json")})
            all_blocks = [b for c in chunks for b in c.blocks]
            logger.info(
                "解析完成 job=%s 页数=%d 文本块=%d",
                task.job_id,
                parse_report.total_pages,
                len(all_blocks),
            )
            if not all_blocks:
                raise RuntimeError("课件中未提取到有效文本块（可能是纯图/扫描件）")
            self.store.save_parsed_blocks(task.document_id, all_blocks, parse_report, job_id=task.job_id, run_token=task.run_token)

            stage = "extracting"
            # 阶段 2：A1 知识点抽取（写事务外执行）
            use_extract_progress = type(self.extractor) is DefaultKnowledgeExtractor
            extract_init_diag = (
                {"extracting_progress": {"done": 0, "total": len(chunks)}}
                if use_extract_progress and chunks
                else None
            )
            self.store.update_job_progress(
                task.job_id,
                status="running",
                progress_stage="extracting",
                run_token=task.run_token,
                diagnostics=extract_init_diag,
            )
            if isinstance(self.extractor, DefaultKnowledgeExtractor):
                self.extractor.run_id = run_id
            client = (_build_client(self.llm, task)
                      if isinstance(self.store, DjangoBuildJobStore) else self.llm)

            def _report_extracting_progress(done: int, total: int) -> None:
                logger.info("知识点抽取进度 job=%s (%d/%d 个片段)", task.job_id, done, total)
                self.store.update_job_progress(
                    task.job_id,
                    status="running",
                    progress_stage="extracting",
                    run_token=task.run_token,
                    diagnostics={"extracting_progress": {"done": done, "total": total}},
                )

            kps, metrics = self.extractor.extract_knowledge_points(
                chunks,
                course_id=task.course_id,
                class_id=task.class_id,
                llm=client,
                locator=self.locator,
                **({"on_progress": _report_extracting_progress} if use_extract_progress else {}),
            )
            active_kp_count = sum(kp.status == "active" for kp in kps)
            logger.info(
                "知识点抽取完成 job=%s 总数=%d 有效=%d",
                task.job_id,
                len(kps),
                active_kp_count,
            )
            self.store.update_job_progress(task.job_id, status="running", progress_stage="extracting", run_token=task.run_token, diagnostics={"extraction": metrics.model_dump(mode="json"), "active_kps": active_kp_count})
            if not active_kp_count:
                raise RuntimeError("A1 未抽取出可用（exact/normalized）知识点，无法继续出题")

            stage = "authoring"
            # 阶段 3：A2 并发批量出题（写事务外执行）
            self.store.update_job_progress(
                task.job_id, status="running", progress_stage="authoring", run_token=task.run_token,
                diagnostics={
                    "authoring_progress": {"done": 0, "total": active_kp_count},
                    "target_question_count": active_kp_count * task.questions_per_kp,
                },
            )

            def _report_authoring_progress(done: int, total: int) -> None:
                logger.info("建库出题进度 job=%s (%d/%d 个知识点)", task.job_id, done, total)
                self.store.update_job_progress(
                    task.job_id,
                    status="running",
                    progress_stage="authoring",
                    run_token=task.run_token,
                    diagnostics={"authoring_progress": {"done": done, "total": total}},
                )

            questions = self._generate_questions_concurrently(
                kps, all_blocks, task.questions_per_kp, run_id,
                on_progress=_report_authoring_progress, client=client, decisions=decisions,
            )
            active_q_count = sum(q.status == "active" for q in questions)
            needs_review_count = sum(q.status == "needs_review" for q in questions)
            self.store.update_job_progress(task.job_id, status="running", progress_stage="authoring", run_token=task.run_token, diagnostics={"a2_decisions": decisions, "authoring": {"active": active_q_count, "needs_review": needs_review_count, "candidates": [q.model_dump(mode="json") for q in questions if q.status == "needs_review"]}})
            if not active_q_count:
                raise RuntimeError("A2 未生成通过自动校验的可投放题目，请检查课件质量或抽检日志")

            stage = "committing"
            # 阶段 4：原子提交并开放合格题目
            self.store.update_job_progress(
                task.job_id, status="running", progress_stage="committing", run_token=task.run_token
            )
            active_q_count, needs_review_count = self.store.commit_build_results(
                job_id=task.job_id,
                document_id=task.document_id,
                kps=kps,
                questions=questions,
                metrics=metrics,
                run_token=task.run_token,
            )
            logger.info(
                "建库任务完成 job=%s 耗时=%.2fs 知识点=%d 开放题=%d 待复核=%d",
                task.job_id,
                time.monotonic() - t0,
                len(kps),
                active_q_count,
                needs_review_count,
            )
        except StaleBuildRun:
            logger.warning("建库任务 %s 执行代号失效", task.job_id)
        except Exception as exc:
            logger.exception("建库任务 %s 失败: %s", task.job_id, exc)
            try:
                self.store.update_job_progress(
                    task.job_id, status="failed", progress_stage="failed",
                    error_message=str(exc), run_token=task.run_token,
                    diagnostics={"a2_decisions": decisions, "failure": {"stage": stage, "message": str(exc)}},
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
        from django.db import transaction
        from app.db import models as db

        now = datetime.now(timezone.utc)
        with transaction.atomic():
            # 先在同事务把对应执行快照标为 interrupted，再更新 BuildJob，避免更新后查不到。
            db.BuildExecution.objects.filter(
                status=db.BuildExecutionStatus.RUNNING,
                job__status=db.BuildJobStatus.RUNNING,
            ).update(
                status=db.BuildExecutionStatus.INTERRUPTED,
                finished_at=now,
                failure_stage="interrupted",
                failure_message="建库进程意外中断，请点击重试",
                updated_at=now,
            )
            return db.BuildJob.objects.filter(status=db.BuildJobStatus.RUNNING).update(
                status=db.BuildJobStatus.INTERRUPTED,
                progress_stage="interrupted",
                error_message="建库进程意外中断，请点击重试",
                run_token="",
                updated_at=now,
            )

    def claim_next_queued_job(self) -> Optional[BuildJobTask]:
        from django.db import transaction
        from app.db import models as db

        for _ in range(4):
            with transaction.atomic():
                row = (db.BuildJob.objects.select_related("document", "course")
                       .filter(status=db.BuildJobStatus.QUEUED, document__publication_enabled=True).order_by("created_at").first())
                if row is None:
                    return None
                token = uuid.uuid4().hex
                now = datetime.now(timezone.utc)
                run_id = f"{row.pk}_{token[:12]}"
                previous = row.diagnostics or {}
                history = list(previous.get("history", []))
                snapshot = {k: v for k, v in previous.items() if k != "history"}
                if snapshot:
                    history.append(snapshot)
                claimed = db.BuildJob.objects.filter(
                    pk=row.pk, status=db.BuildJobStatus.QUEUED,
                    document__publication_enabled=True,
                    document__publication_version=row.document.publication_version,
                ).update(
                    status=db.BuildJobStatus.RUNNING, progress_stage="parsing", error_message="",
                    run_token=token, updated_at=now,
                    diagnostics={"history": history, "run_id": run_id, "started_at": now.isoformat()})
                if not claimed:
                    continue
                # 与任务认领同一事务创建执行快照；创建失败整笔回滚，不会只改 BuildJob 不建执行。
                db.BuildExecution.objects.create(
                    run_id=run_id, job_id=row.pk, run_token=token,
                    status=db.BuildExecutionStatus.RUNNING, started_at=now,
                )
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
            now = datetime.now(timezone.utc)
            rows.update(status=status, error_message=error_message, diagnostics=merged,
                        updated_at=now)
            execution = db.BuildExecution.objects.filter(
                job_id=job_id, run_token=run_token
            ).first()
            if execution is not None:
                execution_diagnostics = dict(execution.diagnostics or {})
                if diagnostics:
                    execution_diagnostics.update(diagnostics)
                updates: dict = {"diagnostics": execution_diagnostics, "updated_at": now}
                if diagnostics and "target_question_count" in diagnostics:
                    updates["target_question_count"] = int(
                        diagnostics["target_question_count"] or 0
                    )
                if status == "failed":
                    failure = ((diagnostics or {}).get("failure")
                               or execution_diagnostics.get("failure") or {})
                    updates.update(
                        status=db.BuildExecutionStatus.FAILED,
                        finished_at=now,
                        failure_stage=str(failure.get("stage", ""))[:32],
                        failure_message=str(failure.get("message", "") or error_message),
                    )
                elif status == "succeeded":
                    updates.update(
                        status=db.BuildExecutionStatus.SUCCEEDED,
                        finished_at=now, failure_stage="", failure_message="",
                    )
                elif status == "interrupted":
                    updates.update(
                        status=db.BuildExecutionStatus.INTERRUPTED,
                        finished_at=now, failure_stage="interrupted",
                        failure_message=error_message or "建库进程意外中断，请点击重试",
                    )
                db.BuildExecution.objects.filter(pk=execution.pk).update(**updates)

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
    ) -> tuple[int, int]:
        from django.db import transaction
        from app.db import models as db

        # 为 KP 与题目 ID 加上 document_id 前缀，避免不同课件/班级主键冲突，且同任务重试幂等
        kp_id_map: dict[str, str] = {}
        with transaction.atomic():
            if not db.BuildJob.objects.filter(
                pk=job_id, document_id=document_id, document__publication_enabled=True,
                status="running", run_token=run_token,
            ).update(progress_stage="committing"):
                raise StaleBuildRun(job_id)
            execution = db.BuildExecution.objects.filter(
                job_id=job_id, run_token=run_token
            ).first()
            execution_run_id = execution.run_id if execution is not None else None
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
            job = db.BuildJob.objects.get(pk=job_id)
            decisions = []
            for q in questions:
                scoped_kp_id = kp_id_map.get(q.kp_id, q.kp_id)
                qid = _scoped_id("q", document_id, q.q_id)
                key = fingerprint(q.stem)
                status, reason, prior = q.status, "", None
                if not q.variant_of and status == "active":
                    prior = db.Question.objects.filter(
                        scope_id=job.classroom_id, stem_fingerprint=key,
                        status="active", variant_of__isnull=True,
                    ).exclude(pk=qid).first()
                    if prior:
                        old_answer = prior.options.filter(option_id=prior.answer).values_list("text", flat=True).first()
                        new_answer = next(opt.text for opt in q.options if opt.id == q.answer)
                        if (old_answer is None or canonical_text(old_answer) != canonical_text(new_answer)
                                or canonical_text(prior.evidence.get("quote", "")) != canonical_text(q.evidence.quote)):
                            status, reason = "needs_review", f"答案或引文冲突，待复核（原题 {prior.pk}）"
                        else:
                            status, reason = "rejected", f"同班开放题重复（原题 {prior.pk}）"
                decisions.append({"candidate_id": q.q_id, "question_id": qid, "fingerprint": key,
                                  "status": status, "reason": reason, "prior_id": prior.pk if prior else None})
                q_row, _ = db.Question.objects.update_or_create(
                    q_id=qid,
                    defaults={
                        "kp_id": scoped_kp_id,
                        "build_execution_id": execution_run_id,
                        "type": q.type,
                        "stem": q.stem,
                        "answer": q.answer,
                        "evidence": q.evidence.model_dump(),
                        "variant_of_id": _scoped_id("q", document_id, q.variant_of) if q.variant_of else None,
                        "variant_axis": q.variant_axis or "",
                        "difficulty": q.difficulty,
                        "status": status,
                        "decision_reason": reason,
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
                if q_row.status == "active":
                    active_q_count += 1
                elif q_row.status == "needs_review":
                    needs_review_count += 1

            diagnostics = dict(job.diagnostics or {})
            diagnostics["publication"] = decisions
            authoring = diagnostics.get("a2_decisions", [])
            diagnostics["fr13"] = {
                "duplicates": sum(d["status"] == "rejected" and bool(d["prior_id"]) for d in decisions)
                              + sum(d.get("stage") == "batch_dedup" for d in authoring),
                "conflicts": sum(d["status"] == "needs_review" and bool(d["prior_id"]) for d in decisions),
                "skipped": sum(d.get("status") == "skipped" for d in authoring),
            }
            db.BuildJob.objects.filter(pk=job_id, status="running", run_token=run_token).update(
                status=db.BuildJobStatus.SUCCEEDED, updated_at=datetime.now(timezone.utc),
                progress_stage="succeeded",
                diagnostics=diagnostics,
                kp_count=len(kps),
                active_question_count=active_q_count,
                needs_review_count=needs_review_count,
                error_message="",
            )
            if execution is not None:
                execution_diagnostics = dict(execution.diagnostics or {})
                execution_diagnostics["publication"] = decisions
                execution_diagnostics["fr13"] = diagnostics["fr13"]
                now = datetime.now(timezone.utc)
                db.BuildExecution.objects.filter(pk=execution.pk).update(
                    diagnostics=execution_diagnostics,
                    status=db.BuildExecutionStatus.SUCCEEDED,
                    finished_at=now, failure_stage="", failure_message="",
                    updated_at=now,
                )
        return active_q_count, needs_review_count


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


def _resolve_worker_lock_path(identity: str) -> str:
    """解析 Worker 互斥锁路径：文件库优先放在数据库同目录，绕开慢速系统 TEMP 目录。"""
    from pathlib import Path

    name = hashlib.sha256(identity.encode()).hexdigest()[:24]
    override_dir = os.environ.get("BUILD_WORKER_LOCK_DIR", "").strip()
    if override_dir and os.path.isdir(override_dir):
        return os.path.join(override_dir, f".course-build-{name}.lock")
    if identity and identity not in (":memory:", "default") and not identity.startswith("file:"):
        db_parent = Path(identity).resolve().parent
        if db_parent.is_dir():
            return os.path.join(str(db_parent), f".course-build-{name}.lock")
    return os.path.join(tempfile.gettempdir(), f"course-build-{name}.lock")


@contextmanager
def worker_instance_lock():
    """同一主机同一数据库只允许一个 Worker，锁在进程退出时释放。"""
    from django.conf import settings

    identity = str(settings.DATABASES["default"].get("NAME", "default"))
    path = _resolve_worker_lock_path(identity)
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

    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )

    from django.conf import settings

    with worker_instance_lock():
        worker = build_default_worker()
        logger.info(
            "建库 Worker 启动：db=%s 并发=%d 轮询间隔=%.1fs",
            settings.DATABASES["default"].get("NAME", "default"),
            worker.max_workers,
            args.poll_interval,
        )
        if args.once:
            worker.recover_interrupted_jobs()
            did_work = worker.run_once()
            if not did_work:
                logger.info("队列暂无待处理建库任务，本次退出。")
        else:
            logger.info("建库 Worker 已就绪，正在监听新上传的课件（按 Ctrl+C 退出）...")
            worker.run_forever(poll_interval_s=args.poll_interval)


if __name__ == "__main__":
    main()
