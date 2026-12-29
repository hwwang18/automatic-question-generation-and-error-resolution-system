"""学生端：班级总览、练习工作区（可随时切题答题卡）、即时反馈、已做记录、错题本和复盘。"""

from __future__ import annotations

import uuid

from urllib.parse import urlencode

from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.db.models import F, Q, Count, OuterRef, Subquery
from django.db.models.expressions import RawSQL
from django.shortcuts import redirect, render
from django.urls import path, reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from app.auth.permissions import auth_service, current_account, student_required
from app.core.fsm import InvalidTransition
from app.core.orchestrator import (
    CONTINUE_INTENT, submission_orchestrator, open_assignments, session_count,
)
from app.core.schemas import StudentQuestionView, PolicyConfig
from app.db import models as db
from app.services.publication import disabled_ids, published_questions, version
from app.services.review_plan import active_plan, create_plan, source_attempt, task_status
from app.modules.resolver import review_service, ReviewConflict

_WRONG_STATE_LABELS = {
    "PENDING": "待练变式",
    "OPEN": "待消解",
    "RETRYING": "练习中",
    "STUBBORN": "顽固错题",
    "BLOCKED": "变式暂不可用",
    "RESOLVED": "已消解",
}


def _is_student_ready(evidence: object) -> bool:
    return isinstance(evidence, dict) and evidence.get("match") in ("exact", "normalized")


def _resolve_doc_id(kp: db.KnowledgePoint, evidence: object = None) -> str:
    if isinstance(evidence, dict) and evidence.get("document_id"):
        return str(evidence["document_id"])
    for src in kp.sources or []:
        if isinstance(src, dict) and src.get("document_id"):
            return str(src["document_id"])
    return ""


def _doc_name_map(class_id: str) -> dict[str, str]:
    return dict(
        db.Document.objects.filter(classroom_id=class_id).values_list(
            "document_id", "original_name"
        )
    )


def _build_student_question_rail(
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
            did = _resolve_doc_id(vq.kp, vq.evidence)
            variant_items.append({"number": f"变{len(variant_items)+1}", "q_id": vq.pk,
                "doc_id": did, "doc_name": doc_names.get(did, ""), "state": "todo", "is_variant": True,
                "is_current": vq.pk == current_q_id,
                "url": reverse("student_question", args=[class_id, vq.pk]) + suffix})
        for index, q in enumerate(selected.select_related("kp").only("q_id", "kp_id", "evidence", "kp__kp_id", "kp__sources").order_by("kp_id", "q_id")[max(0, start-selected_variant_count):max(0, end-selected_variant_count)], max(0, start-selected_variant_count)+1):
            did = _resolve_doc_id(q.kp, q.evidence)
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


def _build_courseware_practice_groups(class_id: str, rail: dict) -> list[dict]:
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


@student_required
@require_GET
def dashboard(request):
    account = current_account(request)
    classes = list(
        db.Classroom.objects.filter(memberships__student_id=account.user_id)
        .distinct()
        .order_by("class_id")
    )
    cards = []
    primary_rail = None
    for classroom in classes:
        rail = _build_student_question_rail(account.user_id, classroom.pk, include_items=False)
        if primary_rail is None:
            primary_rail = rail
        wrong_qs = db.WrongItem.objects.filter(
            student_id=account.user_id, classroom_id=classroom.pk
        )
        cards.append({
            "classroom": classroom,
            "todo_count": rail["todo_count"],
            "done_count_all": rail["done_count_all"],
            "base_total": rail["base_total"],
            "done_pct": rail["done_pct"],
            "history_count": db.Attempt.objects.filter(
                student_id=account.user_id, classroom_id=classroom.pk
            ).count(),
            "wrong_open_count": wrong_qs.exclude(state="RESOLVED").count(),
            "resolved_count": wrong_qs.filter(state="RESOLVED").count(),
        })

    request._student_counts = {
        card["classroom"].pk: {"todo": card["todo_count"], "history": card["history_count"],
                              "wrong_open": card["wrong_open_count"]} for card in cards
    }
    primary_card = cards[0] if cards else None
    courseware_groups = (
        _build_courseware_practice_groups(primary_card["classroom"].pk, primary_rail)
        if primary_card and primary_rail
        else []
    )
    recent_wrong = []
    done = 0
    limit = PolicyConfig().session_max_questions
    resolved_count = 0
    if primary_card is not None:
        cid = primary_card["classroom"].pk
        done = session_count(account.user_id, cid)
        resolved_count = primary_card["resolved_count"]
        recent_wrong = list(
            db.WrongItem.objects.filter(student_id=account.user_id, classroom_id=cid)
            .exclude(state="RESOLVED")
            .select_related("kp")
            .order_by("-last_event_at")[:4]
        )
        for item in recent_wrong:
            item.state_label = _WRONG_STATE_LABELS.get(item.state, item.state)

    return render(request, "student/dashboard.html", {
        "classes": classes,
        "class_cards": cards,
        "primary_card": primary_card,
        "primary_rail": primary_rail,
        "courseware_groups": courseware_groups,
        "recent_wrong": recent_wrong,
        "done": done,
        "limit": limit,
        "resolved_count": resolved_count,
    })


@student_required
@require_GET
def class_home(request, class_id):
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    rail = _build_student_question_rail(account.user_id, class_id, include_items=False)
    done = session_count(account.user_id, class_id)
    limit = PolicyConfig().session_max_questions
    wrong_qs = db.WrongItem.objects.filter(student_id=account.user_id, classroom_id=class_id)
    wrong_open = wrong_qs.exclude(state="RESOLVED").count()
    resolved_count = wrong_qs.filter(state="RESOLVED").count()
    history_count = db.Attempt.objects.filter(
        student_id=account.user_id, classroom_id=class_id
    ).count()
    request._student_counts = {class_id: {"todo": rail["todo_count"], "history": history_count,
                                         "wrong_open": wrong_open}}
    courseware_groups = _build_courseware_practice_groups(class_id, rail)
    recent_wrong = list(
        wrong_qs.exclude(state="RESOLVED")
        .select_related("kp")
        .order_by("-last_event_at")[:5]
    )
    for item in recent_wrong:
        item.state_label = _WRONG_STATE_LABELS.get(item.state, item.state)
    return render(request, "student/class_home.html", {
        "classroom": classroom,
        "rail": rail,
        "courseware_groups": courseware_groups,
        "recent_wrong": recent_wrong,
        "done": done,
        "limit": limit,
        "wrong_open": wrong_open,
        "resolved_count": resolved_count,
        "history_count": history_count,
    })


@student_required
@require_GET
def rail_partial(request, class_id):
    """HTMX 局部刷新右侧答题卡（作答后由服务端重建，移除已消费的变式入口）。"""
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    current_q_id = request.GET.get("current") or None
    rail = _build_student_question_rail(
        account.user_id, class_id, current_q_id=current_q_id,
        doc_filter=request.GET.get("doc", "").strip(), page=request.GET.get("page", 1)
    )
    return render(request, "student/partials/question_rail.html", {
        "classroom": classroom,
        "rail": rail,
        "active_doc_filter": rail["doc_filter"],
    })


@student_required
@require_GET
def practice(request, class_id):
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    if session_count(account.user_id, class_id) >= PolicyConfig().session_max_questions:
        return redirect("student_review", class_id=class_id)
    available = published_questions(class_id).filter(variant_of__isnull=True, evidence__match__in=["exact", "normalized"])
    doc_filter = request.GET.get("doc", "").strip()
    if doc_filter:
        available = available.filter(evidence__document_id=doc_filter)
    question = available.exclude(attempts__student_id=account.user_id).order_by("q_id").first()
    if question is None:
        has_questions = available.exists()
        rail = _build_student_question_rail(account.user_id, class_id, doc_filter=doc_filter,
                                            page=request.GET.get("page", 1))
        return render(request, "student/practice.html", {
            "classroom": classroom,
            "active_doc_filter": rail["doc_filter"],
            "completed": has_questions,
            "rail": rail,
            "done": session_count(account.user_id, class_id),
            "limit": PolicyConfig().session_max_questions,
        })
    url = reverse("student_question", args=[class_id, question.pk])
    return redirect(url + ("?" + urlencode({"doc": doc_filter}) if doc_filter else ""))


@student_required
@require_GET
def question(request, class_id, q_id):
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    full = auth_service.assert_student_question_access(account, class_id, q_id)
    publication_version = version(full.evidence.document_id)
    if publication_version is None:
        raise Http404("课件已停用")
    if not full.evidence.is_student_ready:
        raise Http404("题目出处尚未核实")
    assignment_id = None
    if full.variant_of:
        assignment = db.VariantAssignment.objects.filter(question_id=q_id,
            wrong__student_id=account.user_id, wrong__classroom_id=class_id,
            cycle_no=F("wrong__cycle_no"), revoked=False, consumed=False).first()
        if assignment is None:
            raise Http404("变式不存在或无权访问")
        assignment_id = assignment.pk
    if session_count(account.user_id, class_id) >= PolicyConfig().session_max_questions:
        return redirect("student_review", class_id=class_id)
    safe = StudentQuestionView.from_question(full, assignment_id)
    rail = _build_student_question_rail(account.user_id, class_id, current_q_id=q_id,
        doc_filter=request.GET.get("doc", "").strip(), page=request.GET.get("page", 1))
    return render(request, "student/practice.html", {
        "classroom": classroom,
        "question": safe,
        "publication_version": publication_version,
        "attempt_id": uuid.uuid4().hex,
        "rail": rail,
        "active_doc_filter": rail["doc_filter"],
        "current_doc_name": next(
            (item["doc_name"] for item in rail["items"] if item["is_current"]), ""
        ),
        "done": session_count(account.user_id, class_id),
        "limit": PolicyConfig().session_max_questions,
    })


@student_required
@require_POST
def submit(request, class_id, q_id):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    selected = request.POST.get("selected_option", "")
    attempt_id = request.POST.get("attempt_id", "")
    assignment_id = request.POST.get("variant_assignment_id") or None
    try:
        publication_version = int(request.POST.get("publication_version", "0"))
    except ValueError:
        return HttpResponseBadRequest("投放版本无效")
    try:
        latency = float(request.POST.get("latency_s", "0"))
    except ValueError:
        return HttpResponseBadRequest("作答时间无效")
    if selected not in {"A", "B", "C", "D"} or not attempt_id:
        return HttpResponseBadRequest("请选择一个选项并提交作答标识")
    try:
        response = submission_orchestrator.handle_submission(
            attempt_id=attempt_id, student_id=account.user_id,
            class_id=class_id, q_id=q_id, selected_option=selected,
            latency_s=latency, variant_assignment_id=assignment_id,
            publication_version=publication_version)
    except (InvalidTransition, ValueError) as exc:
        return HttpResponse(str(exc), status=409)
    context = {"result": response, "class_id": class_id,
               "attempt_id": attempt_id, "active_doc_filter": request.POST.get("doc", "")}
    template = ("student/partials/grade.html" if request.headers.get("HX-Request") == "true"
                else "student/result.html")
    return render(request, template, context)


@student_required
@require_http_methods(["GET", "POST"])
def followup(request, class_id, attempt_id):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    attempt = db.Attempt.objects.select_related("question").filter(
        pk=attempt_id, student_id=account.user_id, classroom_id=class_id
    ).first()
    if attempt is None:
        raise Http404("作答不存在或无权访问")
    if version(attempt.question.evidence.get("document_id")) is None:
        return HttpResponse("课件已停用，历史作答仍可查看。")
    if request.method == "GET":
        return render(request, "student/followup_start.html",
                      {"class_id": class_id, "attempt_id": attempt_id,
                       "intent": request.GET.get("intent", "auto"),
                       "revisit": request.GET.get("revisit") == "1"})
    intent = "revisit" if request.POST.get("revisit") == "1" else request.POST.get("intent", "auto")
    return _queue_followup(request, attempt, intent)


def _queue_followup(request, attempt, intent, task=None):
    from app.worker.online import enqueue, QueueFull

    try:
        job = enqueue(attempt, intent, task)
    except QueueFull:
        return HttpResponse("待处理讲解已达上限，判分已保存，请稍后重试。", status=429)
    if job is None:
        return HttpResponse("当前无需生成讲解，作答记录已保存。")
    return _job_response(request, job)


@student_required
@require_GET
def online_status(request, class_id, job_id):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    job = db.OnlineJob.objects.filter(pk=job_id, attempt__student_id=account.user_id,
                                      attempt__classroom_id=class_id).first()
    if not job:
        raise Http404("任务不存在或无权访问")
    return _job_response(request, job)


def _job_response(request, job):
    from app.core.schemas import StudentQuestionView
    from app.worker.online import ACTIVE, EXPIRED

    row = job.attempt
    cid = row.classroom_id
    partial = request.headers.get("HX-Request") == "true"
    if job.status in ACTIVE:
        if job.deadline <= timezone.now():
            return HttpResponse(EXPIRED)
        url = reverse("student_online_status", args=[cid, job.pk])
        template = "student/partials/online_wait.html" if partial else "student/online_wait.html"
        response = render(request, template, {"status_url": url, "class_id": cid}, status=202)
        response["Location"] = url
        response["Retry-After"] = "2"
        response["Cache-Control"] = "no-store"
        return response
    if job.status == "cancelled" or version(job.document_id) != job.publication_version:
        return HttpResponse(job.message or "课件状态已变化，未投放。")
    result = submission_orchestrator._response(row)
    if job.assignment_id and job.wrong.cycle_no == job.cycle_no:
        assignment = open_assignments(job.wrong).filter(pk=job.assignment_id).first()
        if assignment:
            if job.review_task_id:
                return redirect("student_question", class_id=cid, q_id=assignment.question_id)
            result.next_variant = StudentQuestionView.from_question(assignment.question.to_schema(), assignment.pk)
    template = "student/partials/followup.html" if partial else "student/followup.html"
    response = render(request, template, {"result": result, "class_id": cid})
    if partial:
        response["HX-Trigger"] = "rail-refresh"
    response["Cache-Control"] = "no-store"
    return response


@student_required
@require_GET
def history(request, class_id):
    """已做题目记录页：仅展示当前学生本人已提交的作答（含正确答案、解析与课件引文）。"""
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    from django.db.models import Count, Q
    from django.db.models.expressions import RawSQL

    all_attempts = db.Attempt.objects.filter(student_id=account.user_id, classroom_id=class_id)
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
    filter_result = request.GET.get("result", "all").strip() or "all"
    filter_doc = request.GET.get("doc", "").strip()
    filter_kp = request.GET.get("kp", "").strip()
    attempts = all_attempts
    if filter_result in ("correct", "wrong"):
        attempts = attempts.filter(is_correct=filter_result == "correct")
    if filter_doc:
        attempts = attempts.filter(_document_id=filter_doc)
    if filter_kp:
        attempts = attempts.filter(question__kp_id=filter_kp)
    attempts = attempts.annotate(_history_rowid=RawSQL('app_attempt.rowid', [])).order_by("-created_at", "-_history_rowid")
    paginator = Paginator(attempts, 20)
    target_id = request.GET.get("attempt", "").strip()
    target = attempts.filter(pk=target_id).values("created_at", "_history_rowid").first() if target_id else None
    if target:
        before = attempts.filter(Q(created_at__gt=target["created_at"]) | Q(created_at=target["created_at"], _history_rowid__gt=target["_history_rowid"])).count()
        requested_page = before // 20 + 1
    else:
        requested_page = request.GET.get("page", "1")
    page_obj = paginator.get_page(requested_page)
    page_attempts = list(page_obj.object_list.select_related("question__kp", "feedback").prefetch_related("question__options"))
    wrong_by_kp = {w.kp_id: w for w in db.WrongItem.objects.filter(student_id=account.user_id, classroom_id=class_id, kp_id__in=[a.question.kp_id for a in page_attempts])}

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
                _WRONG_STATE_LABELS.get(wrong_item.state, wrong_item.state)
                if wrong_item
                else ""
            ),
        })

    keep_params = {}
    for k, v in (
        ("result", filter_result if filter_result != "all" else ""),
        ("doc", filter_doc),
        ("kp", filter_kp),
    ):
        if v:
            keep_params[k] = v

    return render(request, "student/history.html", {
        "classroom": classroom,
        "records": records,
        "page_obj": page_obj,
        "paginator": paginator,
        "total_filtered": paginator.count,
        "base_query": urlencode(keep_params),
        "summary": summary,
        "docs": docs,
        "kps": kps,
        "filter_result": filter_result,
        "filter_doc": filter_doc,
        "filter_kp": filter_kp,
        "has_active_filters": bool(keep_params),
    })


@student_required
@require_GET
def wrong_book(request, class_id):
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    doc_names = _doc_name_map(class_id)
    all_rows = list(db.WrongItem.objects.filter(student_id=account.user_id,
        classroom_id=class_id).select_related("kp").order_by("-last_event_at"))

    summary = {
        "all": len(all_rows),
        "open": sum(1 for r in all_rows if r.state in ("OPEN", "PENDING", "RETRYING", "BLOCKED")),
        "stubborn": sum(1 for r in all_rows if r.state == "STUBBORN"),
        "resolved": sum(1 for r in all_rows if r.state == "RESOLVED"),
    }

    filter_state = request.GET.get("state", "all").strip() or "all"
    rows = []
    disabled = set(disabled_ids(class_id))
    for item in all_rows:
        if filter_state == "open" and item.state not in ("OPEN", "PENDING", "RETRYING", "BLOCKED"):
            continue
        if filter_state == "stubborn" and item.state != "STUBBORN":
            continue
        if filter_state == "resolved" and item.state != "RESOLVED":
            continue
        doc_id = _resolve_doc_id(item.kp)
        item.disabled = doc_id in disabled
        item.doc_name = doc_names.get(doc_id, "")
        item.state_label = _WRONG_STATE_LABELS.get(item.state, item.state)
        rows.append(item)

    return render(request, "student/wrong_book.html", {
        "classroom": classroom,
        "items": rows,
        "summary": summary,
        "filter_state": filter_state,
    })


@student_required
@require_GET
def continue_wrong(request, class_id, wrong_id):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    item = db.WrongItem.objects.select_related("kp").filter(
        pk=wrong_id, student_id=account.user_id, classroom_id=class_id
    ).first()
    if item is None:
        raise Http404("错题不存在或无权访问")
    if version(_resolve_doc_id(item.kp)) is None:
        return HttpResponse("课件已停用，历史作答仍可查看。", status=409)
    from_plan = request.GET.get("intent") == "plan"
    if from_plan:
        return redirect("student_review", class_id=class_id)
    available = open_assignments(item).first()
    if available:
        return redirect("student_question", class_id=class_id, q_id=available.question_id)
    source = db.WrongItemSource.objects.filter(wrong=item,
        cycle_no=item.cycle_no).order_by("-created_at", "-pk").first()
    if source is None:
        raise Http404("暂无可继续的作答")
    response = redirect("student_followup", class_id=class_id,
                        attempt_id=source.attempt_id)
    if item.state == "RESOLVED":
        response["Location"] += "?revisit=1"
    else:
        intent = CONTINUE_INTENT[item.state]
        response["Location"] += "?" + urlencode({"intent": intent})
    return response


@student_required
@require_GET
def review(request, class_id):
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    reports = db.ReviewReport.objects.filter(student_id=account.user_id, classroom_id=class_id)
    report = reports.filter(summary__attempts__gt=0).first() or reports.first()
    plan = active_plan(account.user_id, class_id) or getattr(report, "plan", None)
    if report and not plan:  # 迁移前的历史计划没有 report 外键
        plan = db.ReviewPlan.objects.filter(student_id=account.user_id,
            classroom_id=class_id, report__isnull=True).first()
    done = session_count(account.user_id, class_id)
    tasks = [] if not plan else list(plan.tasks.select_related("wrong__kp", "plan"))
    now = timezone.now()
    for task in tasks:
        task.display_status = task_status(task, task.wrong)
        task.ready = task.display_status == "pending" and task.available_at <= now
    return render(request, "student/review.html", {
        "classroom": classroom, "report": report, "plan": plan, "done": done,
        "limit": PolicyConfig().session_max_questions, "tasks": tasks,
        "remaining": sum(task.display_status == "pending" for task in tasks),
    })


@student_required
@require_POST
def generate_review(request, class_id):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    try:
        review_service.build_student_review(student_id=account.user_id,
            class_id=class_id)
    except ReviewConflict:
        pass  # 并发请求已经生成这批作答的报告，直接展示已提交结果。
    return redirect("student_review", class_id=class_id)


@student_required
@require_POST
def replan_review(request, class_id):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    with transaction.atomic():
        db.ClassMembership.objects.filter(student_id=account.user_id,
            classroom_id=class_id).update(student_id=F("student_id"))
        report = db.ReviewReport.objects.filter(student_id=account.user_id,
            classroom_id=class_id, summary__attempts__gt=0).first()
        if report:
            policy = PolicyConfig()
            ranked, _ = review_service.rank_student(account.user_id, class_id, policy)
            create_plan(report, ranked, policy, link_report=False)
    return redirect("student_review", class_id=class_id)


@student_required
@require_POST
def start_review_task(request, class_id, task_id):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    task = db.ReviewTask.objects.select_related("plan", "wrong", "assignment").filter(
        pk=task_id, plan__student_id=account.user_id, plan__classroom_id=class_id,
    ).first()
    if task is None:
        raise Http404("复习任务不存在")
    if task_status(task, task.wrong) != "pending" or task.available_at > timezone.now():
        return HttpResponse("此复习任务已失效或尚未开放", status=409)
    if task.assignment and open_assignments(task.wrong).filter(pk=task.assignment_id).exists():
        return redirect("student_question", class_id=class_id, q_id=task.assignment.question_id)
    source = source_attempt(task.wrong)
    if source and source.question.evidence.get("document_id") == task.document_id:
        return _queue_followup(request, source, CONTINUE_INTENT[task.wrong.state], task)
    return HttpResponse("暂未分配到变式，请返回复习计划稍后重试", status=409)


urlpatterns = [
    path("classes/<str:class_id>/online/<str:job_id>/", online_status, name="student_online_status"),
    path("", dashboard, name="student_dashboard"),
    path("classes/<str:class_id>/", class_home, name="student_class_home"),
    path("classes/<str:class_id>/practice/", practice, name="student_practice"),
    path("classes/<str:class_id>/rail/", rail_partial, name="student_rail"),
    path("classes/<str:class_id>/questions/<str:q_id>/", question, name="student_question"),
    path("classes/<str:class_id>/questions/<str:q_id>/submit/", submit, name="student_submit"),
    path("classes/<str:class_id>/attempts/<str:attempt_id>/followup/", followup,
         name="student_followup"),
    path("classes/<str:class_id>/history/", history, name="student_history"),
    path("classes/<str:class_id>/wrong-items/", wrong_book, name="student_wrong_book"),
    path("classes/<str:class_id>/wrong-items/<str:wrong_id>/continue/", continue_wrong,
         name="student_continue_wrong"),
    path("classes/<str:class_id>/review/", review, name="student_review"),
    path("classes/<str:class_id>/review/generate/", generate_review,
         name="student_generate_review"),
    path("classes/<str:class_id>/review/replan/", replan_review, name="student_replan_review"),
    path("classes/<str:class_id>/review/tasks/<int:task_id>/start/", start_review_task,
         name="student_start_review_task"),
]
