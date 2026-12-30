"""在线作答编排：事务内判分与迁移，事务外生成讲解和变式。"""

from __future__ import annotations

import time
import math
from datetime import timedelta
from django.utils import timezone
from django.db.models import Q
from app.db.blocks import block_store
from app.core.schemas import PolicyConfig
from app.core.fingerprints import fingerprint

from django.db import IntegrityError, OperationalError, transaction
from django.http import Http404

from app.core.anchors import DefaultAnchorLocator
from app.core.fsm import InvalidTransition, wrong_fsm
from app.core.ids import new_id
from app.core.llm import GuardedClient, LLMError, build_llm_client
from app.core.schemas import (
    Attempt, Feedback, GradeResult, StudentQuestionView, SubmissionResponse,
    VariantAssignment, WrongEvent, WrongItem, WrongItemSource,
)
from app.db import models as db
from app.services.publication import version
from app.services.review_plan import HISTORICAL_STATUSES, attach_assignment, can_start, latest_source, task_status
from app.modules.author import DefaultQuestionAuthor
from app.modules.grader import grader_service
from app.modules.resolver import variant_scheduler


def attempt_schema(row: db.Attempt) -> Attempt:
    return Attempt(attempt_id=row.pk, student_id=row.student_id,
        class_id=row.classroom_id, q_id=row.question_id, answer=row.answer,
        is_correct=row.is_correct, latency_s=row.latency_s,
        created_at=row.created_at, variant_assignment_id=row.variant_assignment_id)


def wrong_schema(row: db.WrongItem) -> WrongItem:
    return WrongItem(wrong_id=row.pk, student_id=row.student_id,
        class_id=row.classroom_id, kp_id=row.kp_id, state=row.state,
        cycle_no=row.cycle_no, variant_count=row.variant_count,
        max_variants=row.max_variants, first_wrong_at=row.first_wrong_at,
        last_event_at=row.last_event_at, resolved_at=row.resolved_at,
        resolved_by_attempt_id=row.resolved_by_attempt_id,
        sources=[WrongItemSource(attempt_id=s.attempt_id, cycle_no=s.cycle_no)
                 for s in row.sources.all()],
        events=[WrongEvent(at=e.at, type=e.type, cycle_no=e.cycle_no,
                           attempt_id=e.attempt_id, detail=e.detail)
                for e in row.events.all()])


def feedback_schema(row: db.Feedback) -> Feedback:
    return Feedback(feedback_id=row.pk, attempt_id=row.attempt_id,
        misconception=row.misconception, why_wrong=row.why_wrong,
        evidence=row.evidence, contrast=row.contrast, hint=row.hint,
        degraded=row.degraded, instant_variant_q_id=row.instant_variant_id)


# 自动反馈只为待消解项续题。手动请求仍须匹配数据库中的当前状态与轮次。
CONTINUE_INTENT = {
    "PENDING": "practice",
    "BLOCKED": "recover",
    "STUBBORN": "retest",
    "RESOLVED": "revisit",
}


def _can_schedule(wrong, intent):
    if wrong.state in ("PENDING", "BLOCKED") and wrong.variant_count >= wrong.max_variants:
        return False
    if intent in ("auto", "plan"):
        return wrong.state == "PENDING"
    return intent == CONTINUE_INTENT.get(wrong.state) and intent is not None


def open_assignments(wrong):
    return db.VariantAssignment.objects.filter(wrong=wrong, cycle_no=wrong.cycle_no,
        consumed=False, revoked=False, question__status="active").select_related("question")


def session_count(student_id, class_id):
    return db.Attempt.objects.filter(student_id=student_id, classroom_id=class_id,
                                     reviewed_in__isnull=True).count()


def trusted_source(kp, anchor):
    return anchor.is_student_ready and any(
        source.get("match") in ("exact", "normalized")
        and (source.get("document_id"), source.get("page"), source.get("block_id"))
        == (anchor.document_id, anchor.page, anchor.block_id) for source in kp.sources)


class DefaultSubmissionOrchestrator:
    def __init__(self, *, llm=None, author=None, locator=None):
        self.llm = llm
        self.author = author
        self.locator = locator or DefaultAnchorLocator()

    def handle_submission(self, *, attempt_id: str, student_id: str,
                          class_id: str, q_id: str, selected_option: str,
                          latency_s: float, variant_assignment_id: str | None = None,
                          publication_version: int = 0) -> SubmissionResponse:
        for retry in range(4):
            try:
                result = self._handle_submission_once(
                    attempt_id=attempt_id, student_id=student_id,
                    class_id=class_id, q_id=q_id, selected_option=selected_option,
                    latency_s=latency_s, variant_assignment_id=variant_assignment_id,
                    publication_version=publication_version)
                if result is None:
                    raise InvalidTransition("变式资料异常，已撤销。请从错题本继续。")
                return result
            except (IntegrityError, OperationalError):
                # 另一请求可能刚提交同一 attempt_id；结束失败事务后重新读取。
                if retry == 3:
                    raise
                time.sleep(0.02 * (retry + 1))
        raise AssertionError("unreachable")

    def _handle_submission_once(self, *, attempt_id: str, student_id: str,
                                class_id: str, q_id: str, selected_option: str,
                                latency_s: float,
                                variant_assignment_id: str | None,
                                publication_version: int) -> SubmissionResponse | None:
        if not math.isfinite(latency_s):
            raise ValueError("作答时间无效")
        if not attempt_id or len(attempt_id) > 64:
            raise ValueError("作答标识无效")
        with transaction.atomic():
            existing = db.Attempt.objects.select_related("question").filter(pk=attempt_id).first()
            if existing:
                if (existing.student_id, existing.classroom_id, existing.question_id,
                    existing.answer, existing.variant_assignment_id) != (
                    student_id, class_id, q_id, selected_option, variant_assignment_id
                ):
                    raise InvalidTransition("作答标识已被其他提交使用")
                return self._response(existing, duplicate=True)
            if not db.ClassMembership.objects.filter(classroom_id=class_id,
                                                      student_id=student_id).exists():
                raise Http404("班级不存在或无权访问")
            if session_count(student_id, class_id) >= PolicyConfig().session_max_questions:
                raise InvalidTransition("本轮已达到题量上限，请先生成复盘。")
            question_row = db.Question.objects.select_related("kp").prefetch_related("options").filter(
                pk=q_id, kp__classroom_id=class_id, status="active").first()
            if question_row is None:
                raise Http404("题目不存在或无权访问")
            question = question_row.to_schema()
            current_version = version(question.evidence.document_id, lock=True)
            if current_version is None or current_version != publication_version:
                raise InvalidTransition("课件已停用或投放状态已变化，请刷新题单。")
            if not question.evidence.is_student_ready and not variant_assignment_id:
                raise InvalidTransition("题目出处尚未核实")
            assignment_row = None
            if variant_assignment_id:
                assignment_row = db.VariantAssignment.objects.select_for_update().select_related(
                    "wrong").filter(pk=variant_assignment_id,
                    revoked=False, wrong__student_id=student_id, wrong__classroom_id=class_id,
                    question_id=q_id).first()
                if assignment_row is None:
                    raise Http404("变式分配不存在或无权访问")
                task = db.ReviewTask.objects.select_related("plan").filter(
                    assignment=assignment_row).first()
                if task and (task_status(task, assignment_row.wrong) != "pending"
                             or task.available_at > timezone.now()):
                    raise InvalidTransition("此复习任务已失效或尚未开放")
            elif question.variant_of is not None:
                raise InvalidTransition("变式题必须通过有效分配提交")
            wrong_row = db.WrongItem.objects.select_for_update().filter(
                student_id=student_id, classroom_id=class_id, kp_id=question.kp_id).first()
            previous = wrong_schema(wrong_row) if wrong_row else None
            assignment = (VariantAssignment(assignment_id=assignment_row.pk,
                wrong_id=assignment_row.wrong_id, cycle_no=assignment_row.cycle_no,
                q_id=assignment_row.question_id, kind=assignment_row.kind,
                consumed=assignment_row.consumed) if assignment_row else None)
            if assignment and previous and not assignment.consumed and (
                assignment.wrong_id == previous.wrong_id and assignment.cycle_no == previous.cycle_no
            ):
                expected = {"PENDING": "practice", "BLOCKED": "recovery",
                            "STUBBORN": "review", "RESOLVED": "review"}
                if (not trusted_source(question_row.kp, question.evidence)
                        or assignment.kind != expected[previous.state]):
                    assignment_row.revoked = True
                    assignment_row.save(update_fields=["revoked"])
                    if previous.state == "PENDING":
                        item, event = wrong_fsm.mark_blocked(wrong_item=previous,
                            reason="分配类型或出处异常，已撤销并等待恢复")
                        self._save_wrong(item, event, wrong_row, q_id)
                    # 在退出事务后抛出，保留撤销与诊断，绝不记录这次作答。
                    return None
            grade = grader_service.grade_attempt(attempt_id=attempt_id,
                student_id=student_id, class_id=class_id, question=question,
                selected_option=selected_option, latency_s=latency_s,
                variant_assignment_id=variant_assignment_id)
            transition = None
            if not grade.attempt.is_correct or assignment:
                transition = wrong_fsm.apply_attempt_transition(wrong_item=previous,
                    attempt=grade.attempt, question=question, assignment=assignment)
            db.Attempt.objects.create(attempt_id=attempt_id, student_id=student_id,
                classroom_id=class_id, question_id=q_id, answer=selected_option,
                is_correct=grade.attempt.is_correct, latency_s=latency_s,
                created_at=grade.attempt.created_at,
                variant_assignment_id=variant_assignment_id)
            if transition:
                self._save_wrong(transition[0], transition[1], wrong_row, question.q_id)
                if transition[1].type == "REOPEN":
                    db.VariantAssignment.objects.filter(wrong=wrong_row, consumed=False).exclude(
                        pk=variant_assignment_id).exclude(cycle_no=transition[0].cycle_no).update(revoked=True)
            if assignment_row:
                assignment_row.consumed = True
                assignment_row.save(update_fields=["consumed"])
                if task:
                    db.ReviewTask.objects.filter(pk=task.pk, status="pending").update(
                        status="completed", completed_attempt_id=attempt_id,
                        completed_at=grade.attempt.created_at)
            if transition and wrong_row:
                pending = db.ReviewTask.objects.filter(wrong=wrong_row, status="pending")
                if transition[1].type == "REOPEN":
                    pending.exclude(cycle_no=transition[0].cycle_no).update(status="invalid")
                elif transition[1].type == "RESOLVED":
                    pending.filter(cycle_no=transition[0].cycle_no, round_no=1).update(status="skipped")
            return SubmissionResponse(grade=grade,
                wrong_item=transition[0] if transition else previous)

    @staticmethod
    def _save_wrong(item: WrongItem, event: WrongEvent, row: db.WrongItem | None,
                    question_ref: str):
        before = row.state if row else ""
        if row is None:
            row = db.WrongItem(wrong_id=item.wrong_id, student_id=item.student_id,
                classroom_id=item.class_id, kp_id=item.kp_id,
                first_wrong_at=item.first_wrong_at)
        row.generation_token = ""
        row.generation_until = None
        row.state = item.state
        row.cycle_no = item.cycle_no
        row.variant_count = item.variant_count
        row.max_variants = item.max_variants
        row.last_event_at = item.last_event_at
        row.resolved_at = item.resolved_at
        row.resolved_by_attempt_id = item.resolved_by_attempt_id
        row.save()
        if event.attempt_id and event.type not in ("RESOLVED", "REVISIT_OK"):
            db.WrongItemSource.objects.get_or_create(attempt_id=event.attempt_id,
                defaults={"wrong": row, "cycle_no":item.cycle_no})
        db.WrongEvent.objects.create(wrong=row, at=event.at, type=event.type,
            before_state=before, after_state=item.state, question_ref=question_ref,
            policy_limit=item.max_variants,
            cycle_no=event.cycle_no, attempt_id=event.attempt_id, detail=event.detail)

    @staticmethod
    def _response(row: db.Attempt, *, duplicate=False) -> SubmissionResponse:
        wrong = db.WrongItem.objects.filter(student_id=row.student_id,
            classroom_id=row.classroom_id, kp_id=row.question.kp_id).first()
        feedback = db.Feedback.objects.filter(attempt=row).first()
        return SubmissionResponse(grade=GradeResult(attempt=attempt_schema(row),
            correct_answer=row.question.answer, is_duplicate=duplicate),
            feedback=feedback_schema(feedback) if feedback else None,
            wrong_item=wrong_schema(wrong) if wrong else None)

    def complete_followup(self, *, attempt_id: str, student_id: str,
                          class_id: str, revisit: bool = False,
                          intent: str = "auto", review_task_id=None) -> SubmissionResponse:
        """在判分响应之后调用；所有模型请求均处于写事务之外。"""
        row = db.Attempt.objects.select_related("question__kp").filter(
            pk=attempt_id, student_id=student_id, classroom_id=class_id).first()
        if row is None:
            raise Http404("作答不存在或无权访问")
        revision = version(row.question.evidence.get("document_id"))
        if row.is_correct or row.question.status not in HISTORICAL_STATUSES or revision is None:
            return self._response(row)
        wrong = db.WrongItem.objects.filter(student_id=student_id,
            classroom_id=class_id, kp_id=row.question.kp_id).first()
        if not wrong:
            return self._response(row)
        if review_task_id and not can_start(
                review_task_id, wrong, row.question.evidence.get("document_id"), attempt_id=row.pk):
            return self._response(row)
        now = timezone.now()
        token = new_id()
        claimed = db.WrongItem.objects.filter(pk=wrong.pk, cycle_no=wrong.cycle_no,
            last_event_at=wrong.last_event_at).filter(
            Q(generation_until__isnull=True) | Q(generation_until__lt=now)
        ).update(generation_token=token, generation_until=now + timedelta(minutes=5))
        if not claimed:
            return self._response(row)
        wrong.generation_token = token
        try:
            return self._generate(row, wrong, "revisit" if revisit else intent, revision, review_task_id)
        finally:
            db.WrongItem.objects.filter(pk=wrong.pk, generation_token=token).update(
                generation_token="", generation_until=None)

    def _generate(self, row, wrong_row, intent, revision, review_task_id=None, *, online_job=None):
        llm = self.llm or build_llm_client()
        if self.llm is None and hasattr(llm, "deadline"):
            remaining = (online_job.lease_until - timezone.now()).total_seconds() if online_job else 45
            llm.deadline = time.monotonic() + min(45, remaining)
        try:
            return self._generate_with_client(row, wrong_row, intent, llm, revision, review_task_id, online_job)
        finally:
            if self.llm is None and hasattr(llm, "close"):
                llm.close()

    def _generate_with_client(self, row, wrong_row, intent, llm, revision, review_task_id=None, online_job=None):
        question = row.question.to_schema()
        def check():
            if online_job:
                from app.worker.online import check_lease
                check_lease(online_job)
            if version(question.evidence.document_id) != revision:
                raise LLMError("课件已停用或投放状态已变化")

        def publish(question, assignment_id):
            view = StudentQuestionView.from_question(question, assignment_id)
            if online_job:
                from app.worker.online import finish_assignment
                finish_assignment(online_job, assignment_id)
            return view

        llm = GuardedClient(llm, check)
        pages = [question.evidence.page]
        blocks = block_store.load_source_blocks(question.evidence.document_id, pages)
        feedback_row = db.Feedback.objects.filter(attempt=row).first()
        if version(question.evidence.document_id) != revision:
            return self._response(row)
        if feedback_row is None:
            feedback = grader_service.generate_feedback(attempt=attempt_schema(row),
                question=question, source_blocks=blocks, llm=llm,
                locator=self.locator)
            with transaction.atomic():
                if online_job:
                    check()
                if (version(question.evidence.document_id, lock=True) != revision
                        or not db.WrongItem.objects.filter(pk=wrong_row.pk,
                            generation_token=wrong_row.generation_token).exists()):
                    return self._response(row)
                db.Feedback.objects.get_or_create(attempt=row,
                    defaults=dict(feedback_id=feedback.feedback_id,
                        misconception=feedback.misconception, why_wrong=feedback.why_wrong,
                        evidence=feedback.evidence.model_dump() if feedback.evidence else None,
                        contrast=feedback.contrast, hint=feedback.hint,
                        degraded=feedback.degraded))
        if version(question.evidence.document_id) != revision:
            return self._response(row)
        next_view = None
        source = latest_source(wrong_row)
        if source and source.attempt_id == row.pk and _can_schedule(wrong_row, intent):
            existing = open_assignments(wrong_row).first()
            if existing:
                with transaction.atomic():
                    if online_job:
                        check()
                    if not db.WrongItem.objects.filter(
                            pk=wrong_row.pk, generation_token=wrong_row.generation_token).exists():
                        return self._response(row)
                    if not open_assignments(wrong_row).filter(pk=existing.pk).exists():
                        return self._response(row)
                    if review_task_id is None or attach_assignment(review_task_id, wrong_row, existing):
                        next_view = publish(existing.question.to_schema(), existing.pk)
            else:
                next_view = self._create_variant(wrong_row, row, question, blocks, llm, revision,
                                                 publish, review_task_id, check if online_job else None)
        response = self._response(row)
        response.next_variant = next_view
        return response

    def _create_variant(self, wrong_row, row, question, blocks, llm, revision, publish,
                        review_task_id=None, lease_check=None):
        kp = row.question.kp.to_schema()
        history = db.VariantAssignment.objects.filter(wrong__student_id=wrong_row.student_id)
        stems = list(history.order_by("-created_at", "-pk")
                     .values_list("question__stem", flat=True)[:20])
        stems.reverse()
        cycle = history.filter(wrong=wrong_row, cycle_no=wrong_row.cycle_no, revoked=False)
        count = cycle.count()
        take = count % 4 if wrong_row.state in ("STUBBORN", "RESOLVED") else min(count, 4)
        axes = list(cycle.order_by("-created_at", "-pk")
                    .values_list("question__variant_axis", flat=True)[:take])
        generated = None
        if version(question.evidence.document_id) != revision:
            return None
        if blocks:
            try:
                generated = variant_scheduler.generate(kp=kp, blocks=blocks,
                    original_question=question, selected_option=row.answer,
                    seen_stems=stems, seen_axes=axes,
                    author=self.author or DefaultQuestionAuthor(trace=getattr(llm, "trace", None)),
                    llm=llm, locator=self.locator,
                    run_id=f"attempt_{row.pk}" if self.author is None else None)
            except (LLMError, ValueError):
                generated = None
        if generated is not None and (
            generated.evidence.document_id != question.evidence.document_id
            or generated.kp_id != kp.kp_id or generated.variant_of != question.q_id
            or generated.status != "active" or generated.type != "single_choice"
            or not trusted_source(row.question.kp, generated.evidence)
        ):
            generated = None
        with transaction.atomic():
            if lease_check:
                lease_check()
            # Keep ownership until publication. SQLite starts this transaction IMMEDIATE.
            locked = db.WrongItem.objects.select_for_update().filter(pk=wrong_row.pk,
                cycle_no=wrong_row.cycle_no, state=wrong_row.state,
                generation_token=wrong_row.generation_token).first()
            if locked is None:
                return None
            if version(question.evidence.document_id, lock=True) != revision:
                return None
            if review_task_id and not can_start(
                    review_task_id, locked, question.evidence.document_id, attempt_id=row.pk):
                return None
            existing = open_assignments(locked).first()
            if existing:
                if review_task_id is not None and not attach_assignment(review_task_id, locked, existing):
                    return None
                return publish(existing.question.to_schema(), existing.pk)
            if generated is not None:
                # Check again under the write lock, including revoked and earlier cycles.
                key = fingerprint(generated.stem)
                originals = db.Question.objects.filter(kp_id=kp.kp_id, variant_of__isnull=True)
                if (originals.filter(stem_fingerprint=key).exists()
                        or history.filter(question__stem_fingerprint=key).exists()):
                    generated = None
            if generated is None:
                if locked.state == "PENDING":
                    item, event = wrong_fsm.mark_blocked(wrong_item=wrong_schema(locked),
                        reason="合格变式生成失败或无原文块")
                    self._save_wrong(item, event, locked, question.q_id)
                return None
            db.Question.objects.create(q_id=generated.q_id, kp_id=generated.kp_id,
                stem=generated.stem, answer=generated.answer,
                evidence=generated.evidence.model_dump(), variant_of_id=question.q_id,
                variant_axis=generated.variant_axis or "", difficulty=generated.difficulty,
                status="active")
            for index, option in enumerate(generated.options):
                db.QuestionOption.objects.create(question_id=generated.q_id,
                    option_id=option.id, text=option.text,
                    why_wrong=option.why_wrong or "", order=index)
            kind = {"PENDING": "practice", "BLOCKED": "recovery",
                    "STUBBORN": "review", "RESOLVED": "review"}[locked.state]
            assignment = db.VariantAssignment.objects.create(assignment_id=new_id(),
                wrong=locked, cycle_no=locked.cycle_no, question_id=generated.q_id,
                kind=kind)
            if review_task_id is not None and not attach_assignment(review_task_id, locked, assignment):
                transaction.set_rollback(True)
                return None
            return publish(generated, assignment.pk)


submission_orchestrator = DefaultSubmissionOrchestrator()
