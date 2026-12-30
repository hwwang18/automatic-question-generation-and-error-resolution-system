"""A4 变式调度、个人复盘与班级聚合服务。"""

from __future__ import annotations

from app.db.blocks import block_store
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from django.db import transaction
from django.db.models import Count, Q

from app.core.anchors import DefaultAnchorLocator
from app.core.aggregate import class_weakness, student_weakness
from app.core.ids import new_id
from app.core.schemas import (
    ClassReport, PolicyConfig, ReviewPlan, ReviewReport,
)
from app.db import models as db
from app.services.review_plan import active_plan, create_plan, task_status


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
                 seen_stems, seen_axes, author, llm, locator, run_id=None):
        axis = self.choose_axis(selected_option=selected_option,
                                question=original_question, seen_axes=seen_axes)
        if axis is None:
            return None
        return author.generate_variant(kp, blocks, original_question, axis,
                                       seen_stems, llm=llm, locator=locator,
                                       **({"run_id": run_id} if run_id else {}))


class ReviewConflict(Exception):
    """同一批作答已由另一个请求复盘。"""


class DefaultReviewAndReportService:
    @staticmethod
    def rank_student(student_id, class_id, policy, *, attempts=None, items=None):
        if items is None:
            items = db.WrongItem.objects.filter(student_id=student_id, classroom_id=class_id)
        kps = {kp.pk: kp for kp in db.KnowledgePoint.objects.filter(classroom_id=class_id)}
        if attempts is None:
            from app.core.aggregate import student_weakness_grouped
            cutoff = datetime.now(timezone.utc) - timedelta(days=7)
            rows = (db.Attempt.objects.filter(student_id=student_id, classroom_id=class_id, is_correct=False)
                    .values("question__kp_id").annotate(total=Count("pk"),
                        recent=Count("pk", filter=Q(created_at__gte=cutoff))))
            ranked = student_weakness_grouped(items, rows, kps, policy)
        else:
            ranked = student_weakness(items,
                [SimpleNamespace(kp_id=a.question.kp_id, is_correct=a.is_correct,
                                 created_at=a.created_at) for a in attempts], kps, policy)
        return ranked, kps

    def build_student_review(self, *, student_id: str, class_id: str,
                             policy: PolicyConfig | None = None, llm=None):
        policy = policy or PolicyConfig()
        classroom = db.Classroom.objects.get(pk=class_id,
            memberships__student_id=student_id)
        items = list(db.WrongItem.objects.filter(student_id=student_id,
            classroom_id=class_id))
        session_attempts = list(db.Attempt.objects.filter(student_id=student_id,
            classroom_id=class_id, reviewed_in__isnull=True).select_related("question").order_by("-created_at", "-pk"))
        # 新增作答 = 尚未被任何复盘计入的作答。用显式外键而非时间戳比较，
        # 避免同一微秒撞车导致新作答被漏算（见 Attempt.reviewed_in）。
        if not session_attempts:
            previous = db.ReviewReport.objects.filter(student_id=student_id,
                classroom_id=class_id, summary__attempts__gt=0).order_by("-generated_at", "-pk").first()
            plan = active_plan(student_id, class_id) or getattr(previous, "plan", None)
            return (
                ReviewReport.model_validate(dict(
                    report_id=previous.pk, student_id=student_id, course_id=previous.course_id,
                    class_id=class_id, generated_at=previous.generated_at, summary=previous.summary,
                    weak_kps=previous.weak_kps, narrative_md=previous.narrative_md,
                )) if previous else None,
                self._plan_schema(plan) if plan else None,
            )
        ranked, kps = self.rank_student(student_id, class_id, policy, items=items)
        counts = {state: sum(item.state == state for item in items)
                  for state in ("PENDING", "BLOCKED", "STUBBORN", "RESOLVED")}
        summary = dict(attempts=len(session_attempts),
                       wrong=sum(not a.is_correct for a in session_attempts),
                       wrong_items=len(items), **counts)
        report_id = new_id()
        narrative = self._narrative(summary, ranked, self._verified_mistakes(session_attempts, kps))
        report = ReviewReport(report_id=report_id, student_id=student_id,
            course_id=classroom.course_id, class_id=class_id,
            generated_at=datetime.now(timezone.utc), summary=summary,
            weak_kps=ranked, narrative_md=narrative)
        with transaction.atomic():
            row = db.ReviewReport.objects.create(report_id=report.report_id, student_id=student_id,
                course_id=report.course_id, classroom_id=class_id,
                generated_at=report.generated_at, summary=summary, weak_kps=ranked,
                narrative_md=narrative)
            linked = db.Attempt.objects.filter(
                reviewed_in__isnull=True, pk__in=[a.pk for a in session_attempts]
            ).update(reviewed_in_id=report.report_id)
            if linked != len(session_attempts):
                raise ReviewConflict
            plan = active_plan(student_id, class_id)
            if not plan or not any(task_status(task, task.wrong) == "pending" for task in
                                   plan.tasks.select_related("plan", "wrong").filter(status="pending")):
                plan = create_plan(row, ranked, policy)
        return report, self._plan_schema(plan)

    @staticmethod
    def _plan_schema(plan):
        return ReviewPlan(plan_id=plan.pk, student_id=plan.student_id,
            class_id=plan.classroom_id, rounds=plan.rounds, estimate_min=plan.estimate_min)

    @staticmethod
    def _verified_mistakes(attempts, kps: dict) -> list[dict]:
        locator = DefaultAnchorLocator()
        result = []
        seen = set()
        source_cache = {}
        options_cache = {}
        for attempt in attempts:
            if attempt.is_correct or attempt.question.kp_id in seen:
                continue
            question = attempt.question
            evidence = question.evidence or {}
            if evidence.get("match") not in ("exact", "normalized"):
                continue
            source = (evidence.get("document_id"), evidence.get("page"))
            if source not in source_cache:
                source_cache[source] = block_store.load_source_blocks(source[0], [source[1]])
            blocks = source_cache[source]
            quote = evidence.get("quote", "")
            anchor = locator.locate_quote(quote, blocks) if quote and blocks else None
            if not anchor or not anchor.is_student_ready:
                continue
            if question.pk not in options_cache:
                options_cache[question.pk] = {
                    option.option_id: option.why_wrong for option in question.options.all()
                }
            reason = options_cache[question.pk].get(attempt.answer)
            if not reason:
                continue
            result.append(dict(title=kps[question.kp_id].title,
                reason=reason, page=anchor.page, quote=anchor.quote))
            seen.add(question.kp_id)
            if len(result) == 5:
                break
        return result

    @staticmethod
    def _narrative(summary: dict, ranked: list[dict], mistakes: list[dict]) -> str:
        if summary["BLOCKED"]:
            intro = "先回看阻塞知识点的课件依据，再尝试恢复练习。"
        elif summary["STUBBORN"]:
            intro = "先对照课件核对顽固错题的错因，再主动申请再测。"
        elif summary["PENDING"]:
            intro = "按薄弱度优先练习待消解知识点。"
        elif summary["RESOLVED"]:
            intro = "安排回访，检验已消解知识点能否在新情境中应用。"
        else:
            intro = "继续练习本班已开放的题目。"
        if summary["attempts"] and not summary["wrong"]:
            intro = "本轮全部答对。" + intro
        weak = "\n".join(
            f"- {r['title']}（{r['kp_id'][:12] + '…' if len(str(r['kp_id'])) > 18 else r['kp_id']}）："
            f"优先级 {r['weakness']:g}，错误 {r['total']} 次。"
            for r in ranked[:5]
        ) or "- 本次没有薄弱知识点。"
        resolved = "、".join(r["title"] for r in ranked if r.get("state") == "RESOLVED") or "暂无"
        reasons = "\n".join(
            f"- {m['title']}：{m['reason']}（第 {m['page']} 页，原文：\"{m['quote']}\"）"
            for m in mistakes) or "- 暂无可核实的错因引文。"
        if not summary["wrong"]:
            reasons = "本轮无错题。" if summary["attempts"] else "本轮暂无新作答。"
        return (f"## 本次复盘\n\n### 1. 概览\n作答 {summary['attempts']} 次，答错 {summary['wrong']} 次；"
            f"已消解 {summary['RESOLVED']} 项，待消解 {summary['PENDING'] + summary['BLOCKED']} 项，"
            f"顽固 {summary['STUBBORN']} 项。\n\n### 2. 历史薄弱知识点\n{weak}\n\n"
            f"### 3. 本轮错因归纳\n{reasons}\n\n### 4. 当前已消解\n{resolved}\n\n"
            f"### 5. 下轮建议\n{intro}")

    @transaction.atomic
    def build_class_report(self, *, class_id: str, policy: PolicyConfig | None = None) -> ClassReport:
        policy = policy or PolicyConfig()
        classroom = db.Classroom.objects.get(pk=class_id)
        # 同一读事务内复用在班成员子查询，离班历史保留，重新入班后自然恢复。
        members = classroom.memberships.values("student_id")
        students = members.count()
        kps = {kp.pk: kp for kp in db.KnowledgePoint.objects.filter(classroom_id=class_id)}
        now = datetime.now(timezone.utc)
        item_rows = (db.WrongItem.objects.filter(classroom=classroom, student_id__in=members)
            .values("kp_id").annotate(
                unresolved=Count("student_id", filter=Q(state__in=("PENDING", "BLOCKED")), distinct=True),
                stubborn=Count("student_id", filter=Q(state="STUBBORN"), distinct=True),
                blocked=Count("pk", filter=Q(state="BLOCKED"))))
        wrong = db.Attempt.objects.filter(classroom=classroom, student_id__in=members, is_correct=False)
        recent_rows = (wrong.filter(created_at__gte=now - timedelta(days=7))
            .values("question__kp_id").annotate(count=Count("student_id", distinct=True)))
        option_rows = (wrong.values("question__kp_id", "question_id", "answer")
            .annotate(count=Count("pk")).order_by("question__kp_id", "-count", "question_id", "answer"))
        from app.core.aggregate import class_weakness_grouped
        ranked = class_weakness_grouped(kps, students, policy, item_rows, recent_rows, option_rows)
        has_activity = bool(option_rows or item_rows) or db.Attempt.objects.filter(
            classroom=classroom, student_id__in=members).exists()
        report = ClassReport(class_report_id=new_id(), class_id=class_id,
            course_id=classroom.course_id, generated_at=datetime.now(timezone.utc),
            students=students, kp_weakness=ranked, has_activity=has_activity,
            item_quality={"active": db.Question.objects.filter(kp__classroom_id=class_id,
                                                                  status="active").count(),
                          "needs_review": db.Question.objects.filter(kp__classroom_id=class_id,
                                                                        status="needs_review").count(),
                          "rejected": db.Question.objects.filter(kp__classroom_id=class_id,
                                                                    status="rejected").count(),
                          "blocked": sum(row["blocked"] for row in ranked)})
        return report


review_service = DefaultReviewAndReportService()
variant_scheduler = VariantScheduler()
