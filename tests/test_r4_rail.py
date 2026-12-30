from datetime import timedelta
from time import perf_counter
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from app.db import models as db
from app.ui.student import _build_student_question_rail
from tests.test_student_flow import course  # noqa: F401


@pytest.mark.django_db
def test_history_growth_uses_bounded_latest_state(course):
    now = timezone.now()
    def insert(start, stop):
        db.Attempt.objects.bulk_create([db.Attempt(attempt_id=f"a-{i}", student_id="s01", classroom_id="cls_01", question=course, answer="A", is_correct=True, created_at=now - timedelta(seconds=i)) for i in range(start, stop)], batch_size=400)
    for start, stop in ((0,100),(100,10000)):
        insert(start, stop)
        with CaptureQueriesContext(connection) as queries:
            t=perf_counter(); rail=_build_student_question_rail("s01", "cls_01"); elapsed=perf_counter()-t
        sql=[q["sql"] for q in queries if 'app_attempt' in q["sql"]]
        print(f"n={stop} elapsed={elapsed:.4f}s query_count={len(queries)}")
        assert not any(q.lstrip().startswith('SELECT "app_attempt".') for q in sql)
        assert all("LIMIT 1" in q for q in sql)
        with connection.cursor() as cursor:
            cursor.execute("EXPLAIN QUERY PLAN " + sql[-1])
            plan = " ".join(str(row) for row in cursor.fetchall())
        assert "attempt_latest_by_q" in plan
        assert len(rail["base_items"]) == 1
        assert rail["done_count_all"] == 1

@pytest.mark.django_db
@pytest.mark.parametrize("first,last", [(False, True), (True, False)])
def test_latest_attempt_state(course, first, last):
    now = timezone.now()
    for ident, correct in (("z-first", first), ("a-last", last)):
        db.Attempt.objects.create(attempt_id=ident, student_id="s01", classroom_id="cls_01",
            question=course, answer="A", is_correct=correct, created_at=now)
    for _ in range(3):
        rail = _build_student_question_rail("s01", "cls_01")
        assert len(rail["base_items"]) == 1
        assert rail["base_items"][0]["state"] == ("correct" if last else "wrong")
        assert "a-last" in rail["base_items"][0]["url"]


@pytest.mark.django_db
def test_consumed_or_revoked_variant_not_in_rail(course):
    from django.test import Client
    now = timezone.now()
    variant = db.Question.objects.create(q_id="var", kp=course.kp, stem="variant", answer="A",
        evidence=course.evidence, variant_of=course, variant_axis="context")
    wrong = db.WrongItem.objects.create(wrong_id="w", student_id="s01", classroom_id="cls_01",
        kp=course.kp, state="PENDING", first_wrong_at=now, last_event_at=now)
    assignment = db.VariantAssignment.objects.create(assignment_id="v", wrong=wrong, cycle_no=1, question=variant)
    client = Client(); client.force_login(db.User.objects.get(pk="s01"))
    assert _build_student_question_rail("s01", "cls_01")["variant_todo_count"] == 1
    for field in ("consumed", "revoked"):
        setattr(assignment, field, True); assignment.save(update_fields=[field])
        rail = _build_student_question_rail("s01", "cls_01")
        assert rail["variant_todo_count"] == 0
        assert "/questions/var/" not in client.get("/student/classes/cls_01/rail/").content.decode()
        setattr(assignment, field, False); assignment.save(update_fields=[field])


@pytest.mark.django_db
def test_selected_document_limits_detail_and_preserves_navigation(course):
    from django.test import Client
    classroom = db.Classroom.objects.get(pk="cls_01")
    documents = [db.Document(document_id=f"d{i:02d}", classroom=classroom, course_id="c1", file_type="pptx",
        original_name=f"lesson{i}.pptx", stored_path=f"/synthetic/{i}", uploaded_by_id="t01") for i in range(20)]
    db.Document.objects.bulk_create(documents)
    kps = [db.KnowledgePoint(kp_id=f"k{i:02d}", classroom=classroom, course_id="c1", title="topic",
        summary="summary", sources=[{"document_id":f"d{i:02d}"}]) for i in range(20)]
    db.KnowledgePoint.objects.bulk_create(kps)
    db.Question.objects.bulk_create([db.Question(q_id=f"q{i:02d}-{j:03d}", kp=kps[i],
        stem=f"stem {i} {j}", answer="A", scope_id="cls_01", stem_fingerprint=f"{i:02d}-{j:03d}", evidence={"document_id":f"d{i:02d}","match":"exact"})
        for i in range(20) for j in range(100)], batch_size=200)
    with CaptureQueriesContext(connection) as queries:
        rail = _build_student_question_rail("s01", "cls_01", doc_filter="d01")
    assert len(rail["base_items"]) == 100
    assert all(x["doc_id"] == "d01" for x in rail["base_items"])
    detail = [q["sql"] for q in queries if 'app_question' in q["sql"] and 'LIMIT 100' in q["sql"]]
    assert detail and 'd01' in detail[0]
    client = Client(); client.force_login(db.User.objects.get(pk="s01"))
    fragment = client.get("/student/classes/cls_01/rail/?doc=d01&current=q01-000")
    assert fragment.status_code == 200
    html = fragment.content.decode()
    assert 'doc=d01' in html and 'q01-000' in html and 'q02-000' not in html
    assert all('doc=d01' in item['url'] for item in rail['base_items'])

@pytest.mark.django_db
def test_filter_survives_question_navigation_and_htmx_submit(course):
    from django.test import Client
    cls = db.Classroom.objects.get(pk="cls_01")
    db.Document.objects.create(document_id="doc_01", classroom=cls, course_id="c1", file_type="pptx",
        original_name="one.pptx", stored_path="one", uploaded_by_id="t01")
    db.Document.objects.create(document_id="doc_02", classroom=cls, course_id="c1", file_type="pptx",
        original_name="two.pptx", stored_path="two", uploaded_by_id="t01")
    evidence = dict(course.evidence, document_id="doc_02")
    kp = db.KnowledgePoint.objects.create(kp_id="kp2", classroom=cls, course_id="c1", title="topic",
        summary="summary", sources=[evidence])
    for n in (1, 2):
        q = db.Question.objects.create(q_id=f"new-{n}", kp=kp, stem=f"different {n}",
            answer="A", evidence=evidence)
        for i, opt in enumerate("ABCD"):
            db.QuestionOption.objects.create(question=q, option_id=opt, text=f"option {opt}",
                why_wrong="reason" if opt != "A" else "", order=i)
    client = Client(); client.force_login(db.User.objects.get(pk="s01"))
    page = client.get("/student/classes/cls_01/questions/new-1/?doc=doc_02")
    assert page.status_code == 200
    html = page.content.decode()
    assert '/questions/new-2/?doc=doc_02' in html
    assert 'doc=doc_02' in html and 'Q07/' not in html
    submit = client.post("/student/classes/cls_01/questions/new-1/submit/", {
        "selected_option":"A", "attempt_id":"filter-attempt", "publication_version":"0"}, HTTP_HX_REQUEST="true")
    assert submit.status_code == 200
    refresh = client.get("/student/classes/cls_01/rail/?current=new-1&doc=doc_02")
    html = refresh.content.decode()
    assert 'doc=doc_02' in html and 'new-2' in html and 'Q07/' not in html
    assert '?attempt=filter-attempt#attempt-filter-attempt' in html

@pytest.mark.django_db
def test_rail_pages_and_cross_page_navigation(course):
    cls = db.Classroom.objects.get(pk="cls_01")
    db.Document.objects.create(document_id="doc_01", classroom=cls, course_id="c1", file_type="pptx",
        original_name="one.pptx", stored_path="one", uploaded_by_id="t01")
    db.Question.objects.bulk_create([db.Question(q_id=f"p{i:03d}", kp=course.kp,
        stem=f"distinct {i}", answer="A", evidence=course.evidence, scope_id="cls_01",
        stem_fingerprint=f"page-{i}") for i in range(101)])
    first = _build_student_question_rail("s01", "cls_01", "p098", doc_filter="doc_01")
    assert first["pages"] == 2 and len(first["items"]) == 100
    assert "p099" in first["next_todo_url"] and "page=2" in first["next_todo_url"]
    second = _build_student_question_rail("s01", "cls_01", "p099", doc_filter="doc_01", page=2)
    assert len(second["items"]) == 2 and "p098" in second["prev_todo_url"]
    assert "page=1" in second["prev_todo_url"]


@pytest.mark.django_db
def test_variants_are_paginated_without_losing_count(course):
    now = timezone.now()
    for i in range(101):
        kp = db.KnowledgePoint.objects.create(kp_id=f"vk{i}", course_id="c1", classroom_id="cls_01",
            title="topic", summary="summary", sources=[course.evidence])
        wrong = db.WrongItem.objects.create(wrong_id=f"vw{i}", student_id="s01", classroom_id="cls_01",
            kp=kp, state="PENDING", first_wrong_at=now, last_event_at=now)
        variant = db.Question.objects.create(q_id=f"vq{i}", kp=kp, stem=f"variant {i}", answer="A",
            evidence=course.evidence, variant_of=course, variant_axis="context")
        db.VariantAssignment.objects.create(assignment_id=f"va{i:03d}", wrong=wrong, cycle_no=1, question=variant,
            created_at=now)
    first = _build_student_question_rail("s01", "cls_01")
    second = _build_student_question_rail("s01", "cls_01", page=2)
    assert first["variant_todo_count"] == second["variant_todo_count"] == 101
    assert len(first["items"]) == 100 and len(second["items"]) == 2
    assert len(first["variant_items"]) == 100 and len(second["variant_items"]) == 1


@pytest.mark.django_db
def test_courseware_cards_do_not_query_once_per_document(course):
    from app.ui.student import _build_courseware_practice_groups
    cls = db.Classroom.objects.get(pk="cls_01")
    db.Document.objects.bulk_create([db.Document(document_id=f"card-{i}", classroom=cls, course_id="c1",
        file_type="pptx", original_name=f"card{i}.pptx", stored_path="synthetic", uploaded_by_id="t01")
        for i in range(20)])
    rail = _build_student_question_rail("s01", "cls_01", include_items=False)
    with CaptureQueriesContext(connection) as queries:
        _build_courseware_practice_groups("cls_01", rail)
    assert len(queries) == 1

@pytest.mark.django_db
def test_hx_responses_skip_navigation_queries(course):
    from django.test import RequestFactory
    from django.urls import resolve
    from app.ui.context_processors import navigation
    for url in ("/student/classes/cls_01/questions/Q07/submit/",
                "/student/classes/cls_01/attempts/a/followup/",
                "/student/classes/cls_01/online/job/"):
        request = RequestFactory().get(url, HTTP_HX_REQUEST="true")
        request.user = db.User.objects.get(pk="s01")
        request.resolver_match = resolve(url)
        with CaptureQueriesContext(connection) as queries:
            context = navigation(request)
        assert not queries and context["nav_classes"] == []
