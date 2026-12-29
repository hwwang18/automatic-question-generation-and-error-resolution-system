"""学生端查询层：题单、课件练习、历史、错题本与复盘数据访问。"""

from __future__ import annotations

from urllib.parse import urlencode

from django.core.paginator import Paginator
from django.db.models import Count, F, OuterRef, Q, Subquery
from django.db.models.expressions import RawSQL
from django.urls import reverse
from django.utils import timezone

from app.core.orchestrator import CONTINUE_INTENT, open_assignments, session_count
from app.db import models as db
from app.services.publication import disabled_ids, published_questions
from app.services.review_plan import active_plan, first_ready, latest_source, source_attempt, task_status

WRONG_STATE_LABELS = {
    "PENDING": "待练变式",
    "OPEN": "待消解",
    "RETRYING": "练习中",
    "STUBBORN": "顽固错题",
    "BLOCKED": "变式暂不可用",
    "RESOLVED": "已消解",
}


def is_student_ready(evidence: object) -> bool:
    return isinstance(evidence, dict) and evidence.get("match") in ("exact", "normalized")


def resolve_doc_id(kp: db.KnowledgePoint, evidence: object = None) -> str:
    if isinstance(evidence, dict) and evidence.get("document_id"):
        return str(evidence["document_id"])
    for src in kp.sources or []:
        if isinstance(src, dict) and src.get("document_id"):
            return str(src["document_id"])
    return ""


def doc_name_map(class_id: str) -> dict[str, str]:
    return dict(
        db.Document.objects.filter(classroom_id=class_id).values_list(
            "document_id", "original_name"
        )
    )


def build_student_question_rail(
    student_id: str, class_id: str, current_q_id: str | None = None,
    doc_filter: str = "", page: int = 1, *, include_items: bool = True,
) -> dict:
    """数据库聚合各课件，题单最多读取当前分段的 100 条明细。"""
    doc_ids = list(db.Document.objects.filter(classroom_id=class_id)
                   .order_by("created_at", "pk").values_list("pk", flat=True))
    doc_names = {did: f"课件 {index:02d}" for index, did in enumerate(doc_ids, 1)}
    if doc_filter and doc_filter not in doc_ids:
        doc_filter = ""
    # SQLite 的 rowid 是同一时间戳下的服务端插入顺序；随机 attempt_id 不可作次序。
    latest = (db.Attempt.objects.filter(student_id=student_id, classroom_id=class_id,
              question_id=OuterRef("pk")).annotate(_seq=RawSQL("rowid", []))
              .order_by("-created_at", "-_seq"))
    base = (published_questions(class_id).filter(variant_of__isnull=True,
            evidence__match__in=["exact", "normalized"])
            .annotate(_last_id=Subquery(latest.values("attempt_id")[:1]),
                      _last_correct=Subquery(latest.values("is_correct")[:1])))
    groups = list(base.values("evidence__document_id").annotate(
        total=Count("pk"), done=Count("pk", filter=Q(_last_id__isnull=False)),
        correct=Count("pk", filter=Q(_last_correct=True)),
        wrong=Count("pk", filter=Q(_last_correct=False))))
    variants = (db.VariantAssignment.objects.filter(
        wrong__student_id=student_id, wrong__classroom_id=class_id,
        cycle_no=F("wrong__cycle_no"), consumed=False, revoked=False,
        question__status="active", question__evidence__match__in=["exact", "normalized"])
        .exclude(question__evidence__document_id__in=disabled_ids(class_id)))
    variant_groups = list(variants.values("question__evidence__document_id").annotate(total=Count("pk")))
    by_doc = {g["evidence__document_id"] or "": g for g in groups}
    for vg in variant_groups:
        did = vg["question__evidence__document_id"] or ""
        by_doc.setdefault(did, {"total": 0, "done": 0, "correct": 0, "wrong": 0})["variants"] = vg["total"]
    base_total = sum(g["total"] for g in by_doc.values())
    done = sum(g["done"] for g in by_doc.values())
    variant_total = sum(g.get("variants", 0) for g in by_doc.values())
    rail_docs = [{"doc_id": did, "doc_name": doc_names.get(did, "其他课程题目"),
                  "count": g["total"] + g.get("variants", 0)} for did, g in by_doc.items()]
    base_items, variant_items = [], []
    try:
        page = max(1, int(page))
    except (TypeError, ValueError):
        page = 1
    selected = base.filter(evidence__document_id=doc_filter) if doc_filter else base
    selected_variants = variants.filter(question__evidence__document_id=doc_filter) if doc_filter else variants
    selected_count = by_doc.get(doc_filter, {}).get("total", 0) if doc_filter else base_total
    selected_variant_count = by_doc.get(doc_filter, {}).get("variants", 0) if doc_filter else variant_total
    selected_count += selected_variant_count
    pages = max(1, (selected_count + 99) // 100)
    page = min(page, pages)
    suffix = "?" + urlencode({"doc": doc_filter, "page": page}) if doc_filter or page > 1 else ""
    if include_items:
        start, end = (page-1)*100, page*100
        for va in selected_variants.select_related("question__kp").only("pk", "created_at", "question__q_id", "question__kp_id", "question__evidence", "question__kp__kp_id", "question__kp__sources").order_by("created_at", "pk")[start:min(end, selected_variant_count)]:
            vq = va.question
            did = resolve_doc_id(vq.kp, vq.evidence)
            variant_items.append({"number": f"变{len(variant_items)+1}", "q_id": vq.pk,
                "doc_id": did, "doc_name": doc_names.get(did, ""), "state": "todo", "is_variant": True,
                "is_current": vq.pk == current_q_id,
                "url": reverse("student_question", args=[class_id, vq.pk]) + suffix})
        for index, q in enumerate(selected.select_related("kp").only("q_id", "kp_id", "evidence", "kp__kp_id", "kp__sources").order_by("kp_id", "q_id")[max(0, start-selected_variant_count):max(0, end-selected_variant_count)], max(0, start-selected_variant_count)+1):
            did = resolve_doc_id(q.kp, q.evidence)
            state = "todo" if q._last_id is None else ("correct" if q._last_correct else "wrong")
            url = (reverse("student_question", args=[class_id, q.pk]) + suffix if state == "todo"
                   else f"{reverse('student_history', args=[class_id])}?{urlencode({'attempt': q._last_id})}#attempt-{q._last_id}")
            base_items.append({"number": f"{index:02d}", "q_id": q.pk, "doc_id": did,
                "doc_name": doc_names.get(did, ""), "state": state, "is_variant": False,
                "is_current": q.pk == current_q_id, "url": url})
    items = variant_items + base_items
    # 导航仅查询相邻待做题的键；页码按全部条目计算，避免跨页时回跳。
    prev_url = next_url = None
    if include_items:
        ordered_base = selected.order_by("kp_id", "q_id")
        todo_base = ordered_base.filter(_last_id__isnull=True)
        ordered_var = selected_variants.order_by("created_at", "pk")
        current_base = ordered_base.filter(pk=current_q_id).values("pk", "kp_id").first() if current_q_id else None
        current_var = ordered_var.filter(question_id=current_q_id).values("pk", "created_at").first() if current_q_id and not current_base else None
        def base_url(row):
            if not row:
                return None
            rank = selected_variant_count + ordered_base.filter(Q(kp_id__lt=row["kp_id"]) | Q(kp_id=row["kp_id"], pk__lt=row["pk"])).count()
            query = {"page": rank//100+1}
            if doc_filter: query["doc"] = doc_filter
            return reverse("student_question", args=[class_id, row["pk"]]) + "?" + urlencode(query)
        def var_url(row):
            if not row:
                return None
            rank = ordered_var.filter(Q(created_at__lt=row["created_at"]) | Q(created_at=row["created_at"], pk__lt=row["pk"])).count()
            query = {"page": rank//100+1}
            if doc_filter: query["doc"] = doc_filter
            return reverse("student_question", args=[class_id, row["question_id"]]) + "?" + urlencode(query)
        def first_base(qs): return qs.values("pk", "kp_id").first()
        def last_base(qs): return qs.reverse().values("pk", "kp_id").first()
        def first_var(qs): return qs.values("pk", "question_id", "created_at").first()
        def last_var(qs): return qs.reverse().values("pk", "question_id", "created_at").first()
        if current_base:
            before = todo_base.filter(Q(kp_id__lt=current_base["kp_id"]) | Q(kp_id=current_base["kp_id"], pk__lt=current_base["pk"]))
            after = todo_base.filter(Q(kp_id__gt=current_base["kp_id"]) | Q(kp_id=current_base["kp_id"], pk__gt=current_base["pk"]))
            prev_url = base_url(last_base(before)) or var_url(last_var(ordered_var)) or base_url(last_base(after))
            next_url = base_url(first_base(after)) or var_url(first_var(ordered_var)) or base_url(first_base(before))
        elif current_var:
            before = ordered_var.filter(Q(created_at__lt=current_var["created_at"]) | Q(created_at=current_var["created_at"], pk__lt=current_var["pk"]))
            after = ordered_var.filter(Q(created_at__gt=current_var["created_at"]) | Q(created_at=current_var["created_at"], pk__gt=current_var["pk"]))
            prev_url = var_url(last_var(before)) or base_url(last_base(todo_base)) or var_url(last_var(after))
            next_url = var_url(first_var(after)) or base_url(first_base(todo_base)) or var_url(first_var(before))
        else:
            next_url = var_url(first_var(ordered_var)) or base_url(first_base(todo_base))
    return {"items": items, "base_items": base_items, "variant_items": variant_items,
        "rail_docs": rail_docs, "groups": by_doc, "base_total": base_total,
        "done_pct": round(100*done/base_total) if base_total else 0,
        "total_count": base_total+variant_total, "todo_count": base_total-done+variant_total,
        "done_count_all": done, "variant_todo_count": variant_total,
        "prev_todo_url": prev_url, "next_todo_url": next_url,
        "current_q_id": current_q_id or "", "doc_filter": doc_filter, "page": page, "pages": pages, "student_id": student_id}


def build_courseware_practice_groups(class_id: str, rail: dict) -> list[dict]:
    first_todo = (published_questions(class_id).filter(variant_of__isnull=True,
                  evidence__document_id=OuterRef("pk"), evidence__match__in=["exact", "normalized"])
                  .exclude(attempts__student_id=rail["student_id"]).order_by("kp_id", "q_id").values("pk")[:1])
    docs = (db.Document.objects.filter(classroom_id=class_id, publication_enabled=True)
            .annotate(first_todo=Subquery(first_todo)).order_by("-created_at"))
    groups = []
    labels = {d["doc_id"]: d["doc_name"] for d in rail["rail_docs"]}
    for doc in docs:
        g = rail["groups"].get(doc.pk)
        if not g or not (g["total"] or g.get("variants", 0)):
            continue
        url = reverse("student_practice", args=[class_id]) + "?" + urlencode({"doc": doc.pk})
        first = doc.first_todo
        first_url = reverse("student_question", args=[class_id, first]) + "?" + urlencode({"doc": doc.pk}) if first else None
        groups.append({"doc_id": doc.pk, "doc_name": labels.get(doc.pk, "其他课程题目"),
            "file_type": doc.file_type, "page_count": doc.page_count, "version": doc.version,
            "total_count": g["total"], "done_count": g["done"], "correct_count": g["correct"],
            "wrong_count": g["wrong"], "todo_count": g["total"]-g["done"],
            "variant_todo_count": g.get("variants", 0), "first_todo_url": first_url,
            "first_variant_url": url if g.get("variants", 0) else None,
            "done_pct": round(100*g["done"]/g["total"]) if g["total"] else 0,
            "history_url": reverse("student_history", args=[class_id])+"?"+urlencode({"doc": doc.pk})})
    return groups


def student_attempt_count(student_id: str, class_id: str) -> int:
    return db.Attempt.objects.filter(student_id=student_id, classroom_id=class_id).count()


def student_session_count(student_id: str, class_id: str) -> int:
    return session_count(student_id, class_id)


def student_classes(student_id: str) -> list:
    return list(
        db.Classroom.objects.filter(memberships__student_id=student_id)
        .distinct()
        .order_by("class_id")
    )


def student_dashboard_cards(student_id: str) -> tuple[list, list, dict | None]:
    classes = student_classes(student_id)
    cards = []
    primary_rail = None
    for classroom in classes:
        rail = build_student_question_rail(student_id, classroom.pk, include_items=False)
        if primary_rail is None:
            primary_rail = rail
        wrong_qs = db.WrongItem.objects.filter(
            student_id=student_id, classroom_id=classroom.pk
        )
        cards.append({
            "classroom": classroom,
            "todo_count": rail["todo_count"],
            "done_count_all": rail["done_count_all"],
            "base_total": rail["base_total"],
            "done_pct": rail["done_pct"],
            "history_count": student_attempt_count(student_id, classroom.pk),
            "wrong_open_count": wrong_qs.exclude(state="RESOLVED").count(),
            "resolved_count": wrong_qs.filter(state="RESOLVED").count(),
        })
    return classes, cards, primary_rail


def recent_wrong_items(student_id: str, class_id: str, limit: int = 4) -> list:
    items = list(
        db.WrongItem.objects.filter(student_id=student_id, classroom_id=class_id)
        .exclude(state="RESOLVED")
        .select_related("kp")
        .order_by("-last_event_at")[:limit]
    )
    for item in items:
        item.state_label = WRONG_STATE_LABELS.get(item.state, item.state)
    return items


def pending_invitations(student_id: str) -> list:
    return list(
        db.ClassInvitation.objects.filter(
            student_id=student_id,
            status=db.ClassInvitationStatus.PENDING,
        )
        .select_related("classroom", "invited_by")
        .order_by("-created_at")
    )


def student_class_home_summary(
    student_id: str, class_id: str, *, recent_limit: int = 5,
) -> dict:
    wrong_qs = db.WrongItem.objects.filter(student_id=student_id, classroom_id=class_id)
    wrong_open = wrong_qs.exclude(state="RESOLVED").count()
    resolved_count = wrong_qs.filter(state="RESOLVED").count()
    return {
        "wrong_open": wrong_open,
        "resolved_count": resolved_count,
        "history_count": student_attempt_count(student_id, class_id),
        "recent_wrong": recent_wrong_items(student_id, class_id, recent_limit),
    }


def find_next_student_question(
    student_id: str, class_id: str, doc_filter: str = "",
) -> tuple[object | None, bool]:
    available = published_questions(class_id).filter(
        variant_of__isnull=True, evidence__match__in=["exact", "normalized"]
    )
    if doc_filter:
        available = available.filter(evidence__document_id=doc_filter)
    question = available.exclude(attempts__student_id=student_id).order_by("q_id").first()
    if question is not None:
        return question, True
    return None, available.exists()


def find_variant_assignment(student_id: str, class_id: str, q_id: str):
    return db.VariantAssignment.objects.filter(question_id=q_id,
        wrong__student_id=student_id, wrong__classroom_id=class_id,
        cycle_no=F("wrong__cycle_no"), revoked=False, consumed=False).first()


def get_student_attempt(student_id: str, class_id: str, attempt_id: str):
    return db.Attempt.objects.select_related("question").filter(
        pk=attempt_id, student_id=student_id, classroom_id=class_id
    ).first()


def get_student_online_job(student_id: str, class_id: str, job_id: str):
    return db.OnlineJob.objects.filter(pk=job_id, attempt__student_id=student_id,
                                       attempt__classroom_id=class_id).first()


def find_open_assignment(wrong, assignment_id: str):
    return open_assignments(wrong).filter(pk=assignment_id).first()


def first_open_assignment(wrong):
    return open_assignments(wrong).first()


def build_history_data(
    student_id: str, class_id: str, *,
    filter_result: str = "all", filter_doc: str = "", filter_kp: str = "",
    page: object = "1", attempt_id: str = "",
) -> dict:
    all_attempts = db.Attempt.objects.filter(student_id=student_id, classroom_id=class_id)
    counts = all_attempts.aggregate(all_count=Count("pk"), correct_count=Count("pk", filter=Q(is_correct=True)))
    summary = {"all": counts["all_count"], "correct": counts["correct_count"],
               "wrong": counts["all_count"] - counts["correct_count"]}
    # Resolve each historical document in SQLite; return only distinct document IDs.
    document_sql = """(SELECT COALESCE(NULLIF(json_extract(q.evidence, '$.document_id'), ''),
        (SELECT json_extract(j.value, '$.document_id') FROM json_each(k.sources) AS j
         WHERE CASE WHEN j.type = 'object' THEN COALESCE(json_extract(j.value, '$.document_id'), '') != '' ELSE 0 END
         ORDER BY CAST(j.key AS INTEGER) LIMIT 1), '')
        FROM app_question AS q JOIN app_knowledge_point AS k ON k.kp_id = q.kp_id
        WHERE q.q_id = app_attempt.question_id)"""
    all_attempts = all_attempts.annotate(_document_id=RawSQL(document_sql, []))
    kps = list(db.KnowledgePoint.objects.filter(pk__in=all_attempts.values("question__kp_id")).order_by("pk"))
    answered_docs = list(all_attempts.order_by().values_list("_document_id", flat=True).distinct())
    docs = list(db.Document.objects.filter(classroom_id=class_id, pk__in=answered_docs).order_by("-created_at"))
    doc_names = {doc.pk: doc.original_name for doc in docs}
    attempts = all_attempts
    if filter_result in ("correct", "wrong"):
        attempts = attempts.filter(is_correct=filter_result == "correct")
    if filter_doc:
        attempts = attempts.filter(_document_id=filter_doc)
    if filter_kp:
        attempts = attempts.filter(question__kp_id=filter_kp)
    attempts = attempts.annotate(_history_rowid=RawSQL('app_attempt.rowid', [])).order_by("-created_at", "-_history_rowid")
    paginator = Paginator(attempts, 20)
    target = attempts.filter(pk=attempt_id).values("created_at", "_history_rowid").first() if attempt_id else None
    if target:
        before = attempts.filter(Q(created_at__gt=target["created_at"]) | Q(created_at=target["created_at"], _history_rowid__gt=target["_history_rowid"])).count()
        requested_page = before // 20 + 1
    else:
        requested_page = page
    page_obj = paginator.get_page(requested_page)
    page_attempts = list(page_obj.object_list.select_related("question__kp", "feedback").prefetch_related("question__options"))
    wrong_by_kp = {w.kp_id: w for w in db.WrongItem.objects.filter(student_id=student_id, classroom_id=class_id, kp_id__in=[a.question.kp_id for a in page_attempts])}

    records = []
    for att in page_attempts:
        q = att.question
        doc_id = att._document_id
        opt_map = {opt.option_id: opt.text for opt in q.options.all()}
        fb = getattr(att, "feedback", None)
        wrong_item = wrong_by_kp.get(q.kp_id)
        records.append({
            "attempt_id": att.attempt_id,
            "q_id": q.q_id,
            "stem": q.stem,
            "kp_id": q.kp_id,
            "kp_title": q.kp.title,
            "doc_id": doc_id,
            "doc_name": doc_names.get(doc_id, ""),
            "is_variant": bool(q.variant_of_id),
            "selected_option": att.answer,
            "selected_text": opt_map.get(att.answer, ""),
            "is_correct": att.is_correct,
            "correct_answer": q.answer,
            "correct_text": opt_map.get(q.answer, ""),
            "latency_s": round(att.latency_s, 1),
            "created_at": att.created_at,
            "feedback": fb,
            "wrong_item": wrong_item,
            "wrong_state_label": (
                WRONG_STATE_LABELS.get(wrong_item.state, wrong_item.state)
                if wrong_item
                else ""
            ),
        })
    return {
        "records": records,
        "page_obj": page_obj,
        "paginator": paginator,
        "total_filtered": paginator.count,
        "summary": summary,
        "docs": docs,
        "kps": kps,
    }


def build_wrong_book_data(student_id: str, class_id: str, filter_state: str = "all") -> dict:
    doc_names = doc_name_map(class_id)
    all_rows = list(db.WrongItem.objects.filter(student_id=student_id,
        classroom_id=class_id).select_related("kp").order_by("-last_event_at"))
    summary = {
        "all": len(all_rows),
        "open": sum(1 for r in all_rows if r.state in ("OPEN", "PENDING", "RETRYING", "BLOCKED")),
        "stubborn": sum(1 for r in all_rows if r.state == "STUBBORN"),
        "resolved": sum(1 for r in all_rows if r.state == "RESOLVED"),
    }
    rows = []
    disabled = set(disabled_ids(class_id))
    for item in all_rows:
        if filter_state == "open" and item.state not in ("OPEN", "PENDING", "RETRYING", "BLOCKED"):
            continue
        if filter_state == "stubborn" and item.state != "STUBBORN":
            continue
        if filter_state == "resolved" and item.state != "RESOLVED":
            continue
        doc_id = resolve_doc_id(item.kp)
        item.disabled = doc_id in disabled
        item.source_unavailable = not item.disabled and latest_source(item) is None
        item.doc_name = doc_names.get(doc_id, "")
        item.state_label = WRONG_STATE_LABELS.get(item.state, item.state)
        rows.append(item)
    return {"summary": summary, "rows": rows}


def get_student_wrong_item(student_id: str, class_id: str, wrong_id: str):
    return db.WrongItem.objects.select_related("kp").filter(
        pk=wrong_id, student_id=student_id, classroom_id=class_id
    ).first()


def latest_wrong_source(item):
    return latest_source(item)


def build_review_data(student_id: str, class_id: str) -> dict:
    reports = db.ReviewReport.objects.filter(student_id=student_id, classroom_id=class_id)
    report = reports.filter(summary__attempts__gt=0).first() or reports.first()
    plan = active_plan(student_id, class_id) or getattr(report, "plan", None)
    if report and not plan:  # 迁移前的历史计划没有 report 外键
        plan = db.ReviewPlan.objects.filter(student_id=student_id,
            classroom_id=class_id, report__isnull=True).first()
    tasks = [] if not plan else list(plan.tasks.select_related("wrong__kp", "plan"))
    now = timezone.now()
    for task in tasks:
        task.display_status = task_status(task, task.wrong)
        task.ready = task.display_status == "pending" and first_ready(task, task.wrong) == task
        task.waiting = not task.ready and task.display_status == "pending" and task.available_at <= now
    return {
        "report": report, "plan": plan, "tasks": tasks,
        "remaining": sum(task.display_status == "pending" for task in tasks),
        "done": session_count(student_id, class_id),
    }


def resolve_review_task_action(student_id: str, class_id: str, task_id: int) -> dict:
    task = db.ReviewTask.objects.select_related("plan", "wrong", "assignment").filter(
        pk=task_id, plan__student_id=student_id, plan__classroom_id=class_id,
    ).first()
    if task is None:
        return {"action": "missing"}
    ready = first_ready(task, task.wrong)
    if ready is None:
        return {"action": "conflict", "message": "此复习任务已失效或尚未开放"}
    if ready != task:
        if ready.round_no == task.round_no:
            return {"action": "conflict", "message": "请先完成该错题的上一任务"}
        # 到期回访沿用未完成的前轮入口，只启动最早任务。
        task = ready
    if task.assignment and open_assignments(task.wrong).filter(pk=task.assignment_id).exists():
        return {"action": "assignment", "question_id": task.assignment.question_id}
    source = source_attempt(task.wrong)
    if source and source.question.evidence.get("document_id") == task.document_id:
        return {"action": "followup", "source": source,
                "intent": CONTINUE_INTENT[task.wrong.state], "task": task}
    return {"action": "conflict", "message": "暂未分配到变式，请返回复习计划稍后重试"}
