"""学生端：班级总览、练习工作区（可随时切题答题卡）、即时反馈、已做记录、错题本和复盘。"""

from __future__ import annotations

import uuid

from urllib.parse import urlencode

from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.db.models import F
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
    student_id: str, class_id: str, current_q_id: str | None = None
) -> dict:
    """组装学生答题卡（严格安全投影：不含答案、错因、引文与原文摘录）。"""
    # 课件原名可能包含答案；以班内上传顺序编号，跨入口及局部刷新保持一致。
    doc_ids = (db.Document.objects.filter(classroom_id=class_id)
               .order_by("created_at", "pk").values_list("pk", flat=True))
    doc_names = {did: f"课件 {index:02d}" for index, did in enumerate(doc_ids, 1)}
    base_questions = list(
        published_questions(class_id).filter(variant_of__isnull=True)
        .select_related("kp")
        .order_by("kp_id", "q_id")
    )
    base_questions = [q for q in base_questions if _is_student_ready(q.evidence)]

    latest_attempts: dict[str, tuple[str, bool]] = {}
    for att_id, q_id, is_correct in (
        db.Attempt.objects.filter(student_id=student_id, classroom_id=class_id)
        .order_by("-created_at", "-pk")
        .values_list("attempt_id", "question_id", "is_correct")
    ):
        latest_attempts.setdefault(q_id, (att_id, is_correct))

    open_variants = list(
        db.VariantAssignment.objects.filter(
            wrong__student_id=student_id,
            wrong__classroom_id=class_id,
            cycle_no=F("wrong__cycle_no"),
            consumed=False,
            revoked=False,
            question__status="active",
        )
        .select_related("question__kp", "wrong")
        .order_by("created_at", "pk")
    )

    items: list[dict] = []
    todo_urls: list[tuple[str, str]] = []
    variant_todo_count = 0
    doc_counts: dict[str, int] = {}

    for va in open_variants:
        vq = va.question
        if not _is_student_ready(vq.evidence):
            continue
        variant_todo_count += 1
        doc_id = _resolve_doc_id(vq.kp, vq.evidence)
        if doc_id:
            doc_counts[doc_id] = doc_counts.get(doc_id, 0) + 1
        q_url = reverse("student_question", args=[class_id, vq.q_id])
        items.append({
            "number": f"变{variant_todo_count}",
            "q_id": vq.q_id,
            "doc_id": doc_id,
            "doc_name": doc_names.get(doc_id, ""),
            "state": "todo",
            "is_variant": True,
            "is_current": vq.q_id == current_q_id,
            "url": q_url,
        })
        todo_urls.append((vq.q_id, q_url))

    done_count_all = 0
    for idx, q in enumerate(base_questions, 1):
        doc_id = _resolve_doc_id(q.kp, q.evidence)
        if doc_id:
            doc_counts[doc_id] = doc_counts.get(doc_id, 0) + 1
        att_info = latest_attempts.get(q.q_id)
        if att_info is None:
            state = "todo"
            q_url = reverse("student_question", args=[class_id, q.q_id])
            todo_urls.append((q.q_id, q_url))
        else:
            att_id, is_correct = att_info
            state = "correct" if is_correct else "wrong"
            done_count_all += 1
            q_url = f"{reverse('student_history', args=[class_id])}#attempt-{att_id}"

        items.append({
            "number": f"{idx:02d}",
            "q_id": q.q_id,
            "doc_id": doc_id,
            "doc_name": doc_names.get(doc_id, ""),
            "state": state,
            "is_variant": False,
            "is_current": q.q_id == current_q_id,
            "url": q_url,
        })

    rail_docs = [
        {"doc_id": did, "doc_name": doc_names.get(did, "其他课程题目"), "count": cnt}
        for did, cnt in doc_counts.items()
    ]
    base_total = len(base_questions)
    done_pct = round(100 * done_count_all / base_total) if base_total else 0

    prev_todo_url = None
    next_todo_url = None
    if len(todo_urls) > 1:
        ids = [qid for qid, _ in todo_urls]
        if current_q_id in ids:
            pos = ids.index(current_q_id)
            prev_todo_url = todo_urls[(pos - 1) % len(todo_urls)][1]
            next_todo_url = todo_urls[(pos + 1) % len(todo_urls)][1]
        else:
            next_todo_url = todo_urls[0][1]
    elif len(todo_urls) == 1 and todo_urls[0][0] != current_q_id:
        next_todo_url = todo_urls[0][1]

    variant_items = [it for it in items if it["is_variant"]]
    base_items = [it for it in items if not it["is_variant"]]

    return {
        "items": items,
        "variant_items": variant_items,
        "base_items": base_items,
        "rail_docs": rail_docs,
        "base_total": base_total,
        "done_pct": done_pct,
        "total_count": len(items),
        "todo_count": len(todo_urls),
        "done_count_all": done_count_all,
        "variant_todo_count": variant_todo_count,
        "prev_todo_url": prev_todo_url,
        "next_todo_url": next_todo_url,
        "current_q_id": current_q_id or "",
    }


def _build_courseware_practice_groups(class_id: str, rail: dict) -> list[dict]:
    """按课件聚合练习入口：每个课件仅提供 1 个直达其首道未做题的主入口（严禁泄露题干/答案/引文）。"""
    docs = list(db.Document.objects.filter(
        classroom_id=class_id, publication_enabled=True
    ).order_by("-created_at"))
    doc_map = {d.document_id: d for d in docs}
    labels = {d["doc_id"]: d["doc_name"] for d in rail["rail_docs"]}
    order_ids: list[str] = []
    buckets: dict[str, dict] = {}

    def _ensure_bucket(doc_id: str) -> dict:
        if doc_id not in buckets:
            order_ids.append(doc_id)
            doc = doc_map.get(doc_id)
            buckets[doc_id] = {
                "doc_id": doc_id,
                "doc_name": labels.get(doc_id, "其他课程题目"),
                "file_type": doc.file_type if doc else "",
                "page_count": doc.page_count if doc else 0,
                "version": doc.version if doc else 0,
                "total_count": 0,
                "done_count": 0,
                "correct_count": 0,
                "wrong_count": 0,
                "todo_count": 0,
                "first_todo_url": None,
                "variant_todo_count": 0,
                "first_variant_url": None,
            }
        return buckets[doc_id]

    for doc in docs:
        _ensure_bucket(doc.document_id)

    for item in rail.get("base_items", []):
        did = item.get("doc_id") or ""
        b = _ensure_bucket(did)
        b["total_count"] += 1
        state = item.get("state")
        if state == "todo":
            b["todo_count"] += 1
            if b["first_todo_url"] is None:
                b["first_todo_url"] = f"{item['url']}?doc={did}" if did else item["url"]
        elif state == "correct":
            b["done_count"] += 1
            b["correct_count"] += 1
        elif state == "wrong":
            b["done_count"] += 1
            b["wrong_count"] += 1

    for vitem in rail.get("variant_items", []):
        did = vitem.get("doc_id") or ""
        b = _ensure_bucket(did)
        b["variant_todo_count"] += 1
        if b["first_variant_url"] is None:
            b["first_variant_url"] = f"{vitem['url']}?doc={did}" if did else vitem["url"]

    history_base = reverse("student_history", args=[class_id])
    groups = []
    for did in order_ids:
        b = buckets[did]
        if b["total_count"] == 0 and b["variant_todo_count"] == 0:
            continue
        b["done_pct"] = round(100 * b["done_count"] / b["total_count"]) if b["total_count"] else 0
        b["history_url"] = f"{history_base}?doc={did}" if did else history_base
        groups.append(b)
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
        rail = _build_student_question_rail(account.user_id, classroom.pk)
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
    rail = _build_student_question_rail(account.user_id, class_id)
    done = session_count(account.user_id, class_id)
    limit = PolicyConfig().session_max_questions
    wrong_qs = db.WrongItem.objects.filter(student_id=account.user_id, classroom_id=class_id)
    wrong_open = wrong_qs.exclude(state="RESOLVED").count()
    resolved_count = wrong_qs.filter(state="RESOLVED").count()
    history_count = db.Attempt.objects.filter(
        student_id=account.user_id, classroom_id=class_id
    ).count()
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
        account.user_id, class_id, current_q_id=current_q_id
    )
    return render(request, "student/partials/question_rail.html", {
        "classroom": classroom,
        "rail": rail,
        "active_doc_filter": request.GET.get("doc", "").strip(),
    })


@student_required
@require_GET
def practice(request, class_id):
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    if session_count(account.user_id, class_id) >= PolicyConfig().session_max_questions:
        return redirect("student_review", class_id=class_id)
    available = published_questions(class_id).filter(variant_of__isnull=True)
    question = available.exclude(attempts__student_id=account.user_id).order_by("q_id").first()
    if question is None:
        has_questions = available.exists()
        rail = _build_student_question_rail(account.user_id, class_id)
        return render(request, "student/practice.html", {
            "classroom": classroom,
            "completed": has_questions,
            "rail": rail,
            "done": session_count(account.user_id, class_id),
            "limit": PolicyConfig().session_max_questions,
        })
    return redirect("student_question", class_id=class_id, q_id=question.pk)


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
    rail = _build_student_question_rail(account.user_id, class_id, current_q_id=q_id)
    return render(request, "student/practice.html", {
        "classroom": classroom,
        "question": safe,
        "publication_version": publication_version,
        "attempt_id": uuid.uuid4().hex,
        "rail": rail,
        "active_doc_filter": request.GET.get("doc", "").strip(),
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
               "attempt_id": attempt_id}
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
    response = submission_orchestrator.complete_followup(
        attempt_id=attempt_id, student_id=account.user_id, class_id=class_id,
        revisit=request.POST.get("revisit") == "1",
        intent=request.POST.get("intent", "auto"))
    template = ("student/partials/followup.html" if request.headers.get("HX-Request") == "true"
                else "student/followup.html")
    return render(request, template, {"result": response, "class_id": class_id})


@student_required
@require_GET
def history(request, class_id):
    """已做题目记录页：仅展示当前学生本人已提交的作答（含正确答案、解析与课件引文）。"""
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    wrong_by_kp = {
        w.kp_id: w
        for w in db.WrongItem.objects.filter(student_id=account.user_id, classroom_id=class_id)
    }

    attempts = list(
        db.Attempt.objects.filter(student_id=account.user_id, classroom_id=class_id)
        .select_related("question__kp", "feedback")
        .prefetch_related("question__options")
        .order_by("-created_at", "-pk")
    )

    # 筛选器只能列出本人历史已有的知识点和课件，避免空历史也暴露整班标题。
    answered_kps = {a.question.kp_id: a.question.kp for a in attempts}
    kps = [answered_kps[key] for key in sorted(answered_kps)]
    answered_docs = {_resolve_doc_id(a.question.kp, a.question.evidence) for a in attempts}
    docs = list(db.Document.objects.filter(
        classroom_id=class_id, pk__in=answered_docs
    ).order_by("-created_at"))
    doc_names = {doc.pk: doc.original_name for doc in docs}

    summary = {
        "all": len(attempts),
        "correct": sum(1 for a in attempts if a.is_correct),
        "wrong": sum(1 for a in attempts if not a.is_correct),
    }

    filter_result = request.GET.get("result", "all").strip() or "all"
    filter_doc = request.GET.get("doc", "").strip()
    filter_kp = request.GET.get("kp", "").strip()

    records = []
    for att in attempts:
        q = att.question
        doc_id = _resolve_doc_id(q.kp, q.evidence)
        if filter_result == "correct" and not att.is_correct:
            continue
        if filter_result == "wrong" and att.is_correct:
            continue
        if filter_doc and doc_id != filter_doc:
            continue
        if filter_kp and q.kp_id != filter_kp:
            continue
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

    paginator = Paginator(records, 20)
    page_obj = paginator.get_page(request.GET.get("page", "1"))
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
        "records": list(page_obj.object_list),
        "page_obj": page_obj,
        "paginator": paginator,
        "total_filtered": len(records),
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
        result = submission_orchestrator.complete_followup(attempt_id=source.pk,
            student_id=account.user_id, class_id=class_id,
            intent=CONTINUE_INTENT[task.wrong.state], review_task_id=task.pk)
        if result.next_variant:
            return redirect("student_question", class_id=class_id, q_id=result.next_variant.q_id)
    return HttpResponse("暂未分配到变式，请返回复习计划稍后重试", status=409)


urlpatterns = [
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
