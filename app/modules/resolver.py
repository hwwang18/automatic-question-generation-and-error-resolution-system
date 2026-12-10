"""A4 变式调度、个人复盘与班级聚合服务。"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from types import SimpleNamespace

from django.db import transaction

from app.core.anchors import DefaultAnchorLocator
from app.core.aggregate import class_weakness, student_weakness
from app.core.ids import new_id
from app.core.schemas import (
    ClassReport, PolicyConfig, ReviewPlan, ReviewReport, ReviewRound,
)
from app.db import models as db


AXIS_ORDER = ("representation", "context", "distractor", "reverse")


class VariantScheduler:
    """按错误特征挑未用轴；由 A2 负责最终出题与校验。"""

    def choose_axis(self, *, selected_option, question, seen_axes) -> str | None:
        why = next((o.why_wrong or "" for o in question.options
                    if o.id == selected_option), "")
        matched = []
        if any(word in why for word in ("相近", "混淆", "区别", "区分")):
            matched.append("distractor")
        if any(word in why for word in ("表述", "说法", "表征", "形式")):
            matched.append("representation")
        if any(word in why for word in ("反向", "因果", "倒置")):
            matched.append("reverse")
        if any(word in why for word in ("情境", "场景", "迁移")):
            matched.append("context")
        return next((axis for axis in (*matched, *AXIS_ORDER) if axis not in seen_axes), None)

    def generate(self, *, kp, blocks, original_question, selected_option,
                 seen_stems, seen_axes, author, llm, locator):
        axis = self.choose_axis(selected_option=selected_option,
                                question=original_question, seen_axes=seen_axes)
        if axis is None:
            return None
        return author.generate_variant(kp, blocks, original_question, axis,
                                       seen_stems, llm=llm, locator=locator)


class DefaultReviewAndReportService:
    def build_student_review(self, *, student_id: str, class_id: str,
                             policy: PolicyConfig | None = None, llm):
        policy = policy or PolicyConfig()
        classroom = db.Classroom.objects.get(pk=class_id,
            memberships__student_id=student_id)
        items = list(db.WrongItem.objects.filter(student_id=student_id,
            classroom_id=class_id))
        attempts = list(db.Attempt.objects.filter(student_id=student_id,
            classroom_id=class_id).select_related("question__kp"))
        # 新增作答 = 尚未被任何复盘计入的作答。用显式外键而非时间戳比较，
        # 避免同一微秒撞车导致新作答被漏算（见 Attempt.reviewed_in）。
        session_attempts = [a for a in attempts if a.reviewed_in_id is None]
        kps = {kp.pk: kp for kp in db.KnowledgePoint.objects.filter(classroom_id=class_id)}
        ranked = student_weakness(items,
            [SimpleNamespace(kp_id=a.question.kp_id, is_correct=a.is_correct,
                             created_at=a.created_at) for a in attempts], kps, policy)
        counts = {state: sum(item.state == state for item in items)
                  for state in ("PENDING", "BLOCKED", "STUBBORN", "RESOLVED")}
        summary = dict(attempts=len(session_attempts),
                       wrong=sum(not a.is_correct for a in session_attempts),
                       wrong_items=len(items), **counts)
        rounds = self._plan_rounds(ranked, policy)
        plan = ReviewPlan(plan_id=new_id(), student_id=student_id, class_id=class_id,
                          rounds=rounds, estimate_min=sum(r.count for r in rounds) * 2)
        narrative = self._narrative(summary, ranked,
                                    self._verified_mistakes(attempts, kps), llm)
        report = ReviewReport(report_id=new_id(), student_id=student_id,
            course_id=classroom.course_id, class_id=class_id,
            generated_at=datetime.now(timezone.utc), summary=summary,
            weak_kps=ranked, narrative_md=narrative)
        with transaction.atomic():
            db.ReviewReport.objects.create(report_id=report.report_id, student_id=student_id,
                course_id=report.course_id, classroom_id=class_id,
                generated_at=report.generated_at, summary=summary, weak_kps=ranked,
                narrative_md=narrative)
            db.ReviewPlan.objects.create(plan_id=plan.plan_id, student_id=student_id,
                classroom_id=class_id, rounds=[r.model_dump() for r in rounds],
                estimate_min=plan.estimate_min)
            if session_attempts:
                db.Attempt.objects.filter(
                    pk__in=[a.pk for a in session_attempts]
                ).update(reviewed_in_id=report.report_id)
        return report, plan

    @staticmethod
    def _plan_rounds(ranked: list[dict], policy: PolicyConfig) -> list[ReviewRound]:
        budget = policy.session_max_questions
        pending = [r for r in ranked if r.get("state") in ("PENDING", "BLOCKED", "STUBBORN")]
        resolved = [r for r in ranked if r.get("state") == "RESOLVED"]
        specs = [("消解轮：优先处理顽固和待消解知识点", pending, min(budget, max(0, len(pending) * 3))),
                 ("巩固轮：复练已消解但错误较多的知识点", resolved[:2], min(4, max(0, budget - min(budget, len(pending) * 3)))),
                 ("回访轮：隔几天回访已消解知识点", resolved[2:] or resolved[:1], 2)]
        result = []
        for number, (goal, rows, target) in enumerate(specs, 1):
            count = min(target, budget) if rows else 0
            budget -= count
            result.append(ReviewRound(round=number, goal=goal,
                kp_ids=[r["kp_id"] for r in rows],
                wrong_ids=[r["wrong_id"] for r in rows if r.get("wrong_id")],
                count=count))
        return result

    @staticmethod
    def _verified_mistakes(attempts, kps: dict) -> list[dict]:
        locator = DefaultAnchorLocator()
        result = []
        seen = set()
        for attempt in attempts:
            if attempt.is_correct or attempt.question.kp_id in seen:
                continue
            question = attempt.question
            evidence = question.evidence or {}
            if evidence.get("match") not in ("exact", "normalized"):
                continue
            blocks = [block.to_schema() for block in db.DocumentBlock.objects.filter(
                document_id=evidence.get("document_id"), page=evidence.get("page"))]
            quote = evidence.get("quote", "")
            anchor = locator.locate_quote(quote, blocks) if quote and blocks else None
            if not anchor or not anchor.is_student_ready:
                continue
            option = question.options.filter(option_id=attempt.answer).first()
            if option is None or not option.why_wrong:
                continue
            result.append(dict(title=kps[question.kp_id].title,
                reason=option.why_wrong, page=anchor.page, quote=anchor.quote))
            seen.add(question.kp_id)
        return result[:5]

    @staticmethod
    def _narrative(summary: dict, ranked: list[dict], mistakes: list[dict], llm) -> str:
        # 模型只能补一句不含数字/引文的鼓励语；所有事实由下面的代码排版。
        intro = "按优先级逐项练习，做对合格变式后再回访。"
        try:
            raw = llm.generate_json(module="A4", prompt_version="A4_v1",
                system_prompt="只输出 JSON {\"intro\":\"一句简短学习建议\"}，不得写数字、页码、引文或额外事实。",
                user_prompt="请给出一句中性的学习建议，不评价学生本人。")
            candidate = str(raw.get("intro", "")).strip()
            if candidate and len(candidate) <= 80 and not re.search(r"\d|[零一二三四五六七八九十]|[《》“”]", candidate):
                intro = candidate
        except (RuntimeError, ValueError, TypeError):
            pass
        weak = "\n".join(f"- {r['title']}（{r['kp_id']}）：优先级 {r['weakness']:g}，错误 {r['total']} 次。"
                         for r in ranked[:5]) or "- 本次没有薄弱知识点。"
        resolved = "、".join(r["title"] for r in ranked if r.get("state") == "RESOLVED") or "暂无"
        reasons = "\n".join(
            f"- {m['title']}：{m['reason']}（第 {m['page']} 页，原文：\"{m['quote']}\"）"
            for m in mistakes) or "- 暂无可核实的错因引文。"
        return (f"## 本次复盘\n\n### 1. 概览\n作答 {summary['attempts']} 次，答错 {summary['wrong']} 次；"
            f"已消解 {summary['RESOLVED']} 项，待消解 {summary['PENDING'] + summary['BLOCKED']} 项，"
            f"顽固 {summary['STUBBORN']} 项。\n\n### 2. 薄弱知识点\n{weak}\n\n"
            f"### 3. 错因归纳\n{reasons}\n\n### 4. 当前已消解\n{resolved}\n\n"
            f"### 5. 下轮建议\n{intro}")

    def build_class_report(self, *, class_id: str, policy: PolicyConfig | None = None) -> ClassReport:
        policy = policy or PolicyConfig()
        classroom = db.Classroom.objects.get(pk=class_id)
        students = db.ClassMembership.objects.filter(classroom_id=class_id).count()
        kps = {kp.pk: kp for kp in db.KnowledgePoint.objects.filter(classroom_id=class_id)}
        items = list(db.WrongItem.objects.filter(classroom_id=class_id))
        attempts = list(db.Attempt.objects.filter(classroom_id=class_id)
                        .select_related("question__kp"))
        ranked = class_weakness(items,
            [SimpleNamespace(kp_id=a.question.kp_id, student_id=a.student_id,
                             answer=a.answer, is_correct=a.is_correct,
                             created_at=a.created_at) for a in attempts],
            kps, students, policy)
        report = ClassReport(class_report_id=new_id(), class_id=class_id,
            course_id=classroom.course_id, generated_at=datetime.now(timezone.utc),
            students=students, kp_weakness=ranked,
            item_quality={"active": db.Question.objects.filter(kp__classroom_id=class_id,
                                                                  status="active").count(),
                          "needs_review": db.Question.objects.filter(kp__classroom_id=class_id,
                                                                        status="needs_review").count(),
                          "rejected": db.Question.objects.filter(kp__classroom_id=class_id,
                                                                    status="rejected").count(),
                          "blocked": db.WrongItem.objects.filter(classroom_id=class_id,
                                                                  state="BLOCKED").count()})
        db.ClassReport.objects.create(class_report_id=report.class_report_id,
            classroom_id=class_id, course_id=report.course_id,
            generated_at=report.generated_at, students=students,
            kp_weakness=ranked, item_quality=report.item_quality)
        return report


review_service = DefaultReviewAndReportService()
variant_scheduler = VariantScheduler()
