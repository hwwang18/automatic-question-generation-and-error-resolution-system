"""在线作答编排：事务内判分与迁移，事务外生成讲解和变式。"""

from __future__ import annotations

import time

from django.db import IntegrityError, OperationalError, transaction
from django.http import Http404

from app.core.anchors import DefaultAnchorLocator
from app.core.fsm import InvalidTransition, wrong_fsm
from app.core.ids import new_id
from app.core.llm import LLMError, MockLLM, build_llm_client
from app.core.schemas import (
    Attempt, Feedback, GradeResult, StudentQuestionView, SubmissionResponse,
    VariantAssignment, WrongEvent, WrongItem, WrongItemSource,
)
from app.db import models as db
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


class DefaultSubmissionOrchestrator:
    def __init__(self, *, llm=None, author=None, locator=None):
        self.llm = llm
        self.author = author or DefaultQuestionAuthor()
        self.locator = locator or DefaultAnchorLocator()

    def handle_submission(self, *, attempt_id: str, student_id: str,
                          class_id: str, q_id: str, selected_option: str,
                          latency_s: float, variant_assignment_id: str | None = None) -> SubmissionResponse:
        for retry in range(4):
            try:
                return self._handle_submission_once(
                    attempt_id=attempt_id, student_id=student_id,
                    class_id=class_id, q_id=q_id, selected_option=selected_option,
                    latency_s=latency_s, variant_assignment_id=variant_assignment_id)
            except (IntegrityError, OperationalError):
                # 另一请求可能刚提交同一 attempt_id；结束失败事务后重新读取。
                if retry == 3:
                    raise
                time.sleep(0.02 * (retry + 1))
        raise AssertionError("unreachable")

    def _handle_submission_once(self, *, attempt_id: str, student_id: str,
                                class_id: str, q_id: str, selected_option: str,
                                latency_s: float,
                                variant_assignment_id: str | None) -> SubmissionResponse:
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
            question_row = db.Question.objects.select_related("kp").prefetch_related("options").filter(
                pk=q_id, kp__classroom_id=class_id, status="active").first()
            if question_row is None:
                raise Http404("题目不存在或无权访问")
            question = question_row.to_schema()
            if not question.evidence.is_student_ready:
                raise InvalidTransition("题目出处尚未核实")
            assignment_row = None
            if variant_assignment_id:
                assignment_row = db.VariantAssignment.objects.select_for_update().select_related(
                    "wrong").filter(pk=variant_assignment_id,
                    wrong__student_id=student_id, wrong__classroom_id=class_id,
                    question_id=q_id).first()
                if assignment_row is None:
                    raise Http404("变式分配不存在或无权访问")
            elif question.variant_of is not None:
                raise InvalidTransition("变式题必须通过有效分配提交")
            wrong_row = db.WrongItem.objects.select_for_update().filter(
                student_id=student_id, classroom_id=class_id, kp_id=question.kp_id).first()
            previous = wrong_schema(wrong_row) if wrong_row else None
            assignment = (VariantAssignment(assignment_id=assignment_row.pk,
                wrong_id=assignment_row.wrong_id, cycle_no=assignment_row.cycle_no,
                q_id=assignment_row.question_id, kind=assignment_row.kind,
                consumed=assignment_row.consumed) if assignment_row else None)
            if assignment and not any(s.get("document_id") == question.evidence.document_id
                                      for s in question_row.kp.sources):
                raise InvalidTransition("变式出处不属于原知识点")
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
                self._save_wrong(transition[0], transition[1], wrong_row)
            if assignment_row:
                assignment_row.consumed = True
                assignment_row.save(update_fields=["consumed"])
            return SubmissionResponse(grade=grade,
                wrong_item=transition[0] if transition else previous)

    @staticmethod
    def _save_wrong(item: WrongItem, event: WrongEvent, row: db.WrongItem | None):
        if row is None:
            row = db.WrongItem(wrong_id=item.wrong_id, student_id=item.student_id,
                classroom_id=item.class_id, kp_id=item.kp_id,
                first_wrong_at=item.first_wrong_at)
        row.state = item.state
        row.cycle_no = item.cycle_no
        row.variant_count = item.variant_count
        row.max_variants = item.max_variants
        row.last_event_at = item.last_event_at
        row.resolved_at = item.resolved_at
        row.resolved_by_attempt_id = item.resolved_by_attempt_id
        row.save()
        if event.attempt_id and not event.type == "RESOLVED":
            db.WrongItemSource.objects.get_or_create(attempt_id=event.attempt_id,
                defaults={"wrong": row, "cycle_no":item.cycle_no})
        db.WrongEvent.objects.create(wrong=row, at=event.at, type=event.type,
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
                          class_id: str) -> SubmissionResponse:
        """在判分响应之后调用；所有模型请求均处于写事务之外。"""
        row = db.Attempt.objects.select_related("question__kp").filter(
            pk=attempt_id, student_id=student_id, classroom_id=class_id).first()
        if row is None:
            raise Http404("作答不存在或无权访问")
        if row.is_correct:
            return self._response(row)
        try:
            llm = self.llm or build_llm_client()
        except LLMError:
            llm = MockLLM()
        question = row.question.to_schema()
        pages = [question.evidence.page]
        blocks = [b.to_schema() for b in db.DocumentBlock.objects.filter(
            document_id=question.evidence.document_id, page__in=pages)]
        if not blocks:
            kp_pages = [source.get("page") for source in row.question.kp.sources
                        if isinstance(source, dict) and source.get("page")]
            blocks = [b.to_schema() for b in db.DocumentBlock.objects.filter(
                document_id=question.evidence.document_id, page__in=kp_pages)]
        feedback_row = db.Feedback.objects.filter(attempt=row).first()
        if feedback_row is None:
            feedback = grader_service.generate_feedback(attempt=attempt_schema(row),
                question=question, source_blocks=blocks, llm=llm,
                locator=self.locator)
            with transaction.atomic():
                feedback_row, _ = db.Feedback.objects.get_or_create(attempt=row,
                    defaults=dict(feedback_id=feedback.feedback_id,
                        misconception=feedback.misconception, why_wrong=feedback.why_wrong,
                        evidence=feedback.evidence.model_dump() if feedback.evidence else None,
                        contrast=feedback.contrast, hint=feedback.hint,
                        degraded=feedback.degraded))
        wrong_row = db.WrongItem.objects.filter(student_id=student_id,
            classroom_id=class_id, kp_id=question.kp_id).first()
        next_view = None
        if wrong_row and wrong_row.state in ("PENDING", "BLOCKED", "STUBBORN"):
            existing = db.VariantAssignment.objects.filter(wrong=wrong_row,
                cycle_no=wrong_row.cycle_no, consumed=False,
                question__status="active").select_related("question").first()
            if existing:
                next_view = StudentQuestionView.from_question(existing.question.to_schema(),
                    existing.pk)
            else:
                next_view = self._create_variant(wrong_row, row, question, blocks, llm)
        response = self._response(row)
        response.next_variant = next_view
        return response

    def _create_variant(self, wrong_row, row, question, blocks, llm):
        kp = row.question.kp.to_schema()
        seen = list(db.VariantAssignment.objects.filter(wrong=wrong_row,
            cycle_no=wrong_row.cycle_no).select_related("question"))
        generated = None
        if blocks:
            try:
                generated = variant_scheduler.generate(kp=kp, blocks=blocks,
                    original_question=question, selected_option=row.answer,
                    seen_stems=[a.question.stem for a in seen],
                    seen_axes=[a.question.variant_axis for a in seen],
                    author=self.author, llm=llm, locator=self.locator)
            except (LLMError, ValueError):
                generated = None
        if generated is not None and (
            generated.kp_id != kp.kp_id or generated.variant_of != question.q_id
            or generated.status != "active" or generated.type != "single_choice"
            or not generated.evidence.is_student_ready
            or not any(source.get("document_id") == generated.evidence.document_id
                       for source in row.question.kp.sources)
        ):
            generated = None
        if generated is None:
            if wrong_row.state == "PENDING":
                with transaction.atomic():
                    locked = db.WrongItem.objects.select_for_update().get(pk=wrong_row.pk)
                    if locked.state == "PENDING" and not db.VariantAssignment.objects.filter(
                        wrong=locked, cycle_no=locked.cycle_no, consumed=False).exists():
                        item, event = wrong_fsm.mark_blocked(wrong_item=wrong_schema(locked),
                                                              reason="合格变式生成失败或无原文块")
                        self._save_wrong(item, event, locked)
            return None
        with transaction.atomic():
            locked = db.WrongItem.objects.select_for_update().get(pk=wrong_row.pk)
            if locked.cycle_no != wrong_row.cycle_no or locked.state != wrong_row.state:
                return None
            existing = db.VariantAssignment.objects.filter(wrong=locked,
                cycle_no=locked.cycle_no, consumed=False).select_related("question").first()
            if existing:
                return StudentQuestionView.from_question(existing.question.to_schema(), existing.pk)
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
                    "STUBBORN": "review"}[locked.state]
            assignment = db.VariantAssignment.objects.create(assignment_id=new_id(),
                wrong=locked, cycle_no=locked.cycle_no, question_id=generated.q_id,
                kind=kind)
        return StudentQuestionView.from_question(generated, assignment.pk)


submission_orchestrator = DefaultSubmissionOrchestrator()
