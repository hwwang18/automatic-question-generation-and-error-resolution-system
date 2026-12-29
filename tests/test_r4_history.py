import time
import tracemalloc
import pytest
from django.utils import timezone
from tests.test_student_flow import course
from app.db import models as db
from app.modules.resolver import DefaultReviewAndReportService

@pytest.mark.django_db
def test_report_60000_baseline(course, django_assert_num_queries):
    cls = db.Classroom.objects.get(pk='cls_01')
    students = [db.User(id=f'perf{i}', username=f'perf{i}') for i in range(60)]
    db.User.objects.bulk_create(students)
    db.ClassMembership.objects.bulk_create([db.ClassMembership(classroom=cls, student=s) for s in students])
    now = timezone.now()
    db.Attempt.objects.bulk_create([db.Attempt(attempt_id=f'p{i}', student=students[i // 1000], classroom=cls, question=course, answer='B', is_correct=False, created_at=now) for i in range(60000)], batch_size=500)
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    tracemalloc.start()
    t = time.perf_counter()
    with CaptureQueriesContext(connection) as queries:
        report = DefaultReviewAndReportService().build_class_report(class_id=cls.pk)
    elapsed = time.perf_counter() - t
    select_sql = [q["sql"] for q in queries if "app_attempt" in q["sql"] and q["sql"].lstrip().upper().startswith("SELECT")]
    assert select_sql and all("GROUP BY" in sql.upper() for sql in select_sql)
    print(f"REPORT_SQL queries={len(queries)} attempt_group_queries={len(select_sql)}")
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    print(f'REPORT_PERF seconds={elapsed:.3f} peak_bytes={peak} wrong={report.kp_weakness[0]["top_wrong_count"]}')
    assert report.kp_weakness[0]['top_wrong_count'] == 60000

@pytest.mark.django_db
def test_history_pages_filter_and_target(course, client):
    student = db.User.objects.get(pk='s01')
    now = timezone.now()
    db.Attempt.objects.bulk_create([db.Attempt(attempt_id=f'h{i:03}', student=student, classroom_id='cls_01', question=course, answer='B', is_correct=i >= 23, created_at=now) for i in range(103)])
    client.force_login(student)
    url = '/student/classes/cls_01/history/'
    ids = []
    for page in range(1, 7):
        response = client.get(url, {'page': page})
        assert response.status_code == 200
        ids.extend(r['attempt_id'] for r in response.context['records'])
    assert len(ids) == len(set(ids)) == 103
    assert ids == [f'h{i:03}' for i in reversed(range(103))]
    first = client.get(url, {'result': 'wrong'})
    second = client.get(url, {'result': 'wrong', 'page': 2})
    assert first.context['total_filtered'] == 23
    assert len(first.context['records']) == 20 and len(second.context['records']) == 3
    assert all(not r['is_correct'] for r in first.context['records'] + second.context['records'])
    target = ids[44]
    response = client.get(url, {'attempt': target})
    assert response.context['page_obj'].number == 3
    assert target in [r['attempt_id'] for r in response.context['records']]

@pytest.mark.django_db
def test_empty_history_and_report(course, client):
    client.force_login(db.User.objects.get(pk='s01'))
    response = client.get('/student/classes/cls_01/history/')
    assert response.status_code == 200 and not response.context['records']
    report = DefaultReviewAndReportService().build_class_report(class_id='cls_01')
    assert report.students > 0 and report.assessed_weakness == []
    assert report.kp_weakness[0]['unresolved_rate'] == 0
    client.force_login(db.User.objects.get(pk='t01'))
    page = client.get('/teacher/classes/cls_01/report/')
    assert page.status_code == 200 and '\u672a\u8bc4\u6d4b' in page.content.decode()
    db.ClassMembership.objects.filter(classroom_id='cls_01').delete()
    report = DefaultReviewAndReportService().build_class_report(class_id='cls_01')
    assert report.students == 0 and report.assessed_weakness == []
    assert report.kp_weakness[0]['unresolved_rate'] is None
    client.force_login(db.User.objects.get(pk='t01'))
    page = client.get('/teacher/classes/cls_01/report/')
    assert page.status_code == 200 and '\u672a\u8bc4\u6d4b' in page.content.decode()

@pytest.mark.django_db
def test_grouped_matches_reference(course):
    from datetime import timedelta
    from types import SimpleNamespace
    from app.core.aggregate import class_weakness
    from app.core.schemas import PolicyConfig
    cls = db.Classroom.objects.get(pk='cls_01')
    student = db.User.objects.get(pk='s01')
    now = timezone.now()
    db.Attempt.objects.bulk_create([db.Attempt(attempt_id=f'r{i}', student=student, classroom=cls, question=course, answer=answer, is_correct=correct, created_at=now-timedelta(days=days)) for i, (answer, correct, days) in enumerate([('B', False, 6), ('C', False, 8), ('A', True, 0)])])
    kps = {kp.pk: kp for kp in db.KnowledgePoint.objects.filter(classroom=cls)}
    attempts = [SimpleNamespace(kp_id=a.question.kp_id, student_id=a.student_id, q_id=a.question_id, answer=a.answer, is_correct=a.is_correct, created_at=a.created_at) for a in db.Attempt.objects.filter(classroom=cls).select_related('question')]
    expected = class_weakness([], attempts, kps, cls.memberships.count(), PolicyConfig(), now=now)
    actual = DefaultReviewAndReportService().build_class_report(class_id=cls.pk)
    assert actual.kp_weakness == expected

@pytest.mark.django_db
def test_grouped_states_and_exact_seven_day_boundary(course, monkeypatch):
    from datetime import timedelta, datetime
    from types import SimpleNamespace
    from app.core.aggregate import class_weakness
    from app.core.schemas import PolicyConfig
    import app.modules.resolver as resolver
    now = timezone.now()
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now
    monkeypatch.setattr(resolver, 'datetime', FixedDatetime)
    cls = db.Classroom.objects.get(pk='cls_01')
    students = [db.User.objects.get(pk='s01')]
    for i in range(2):
        student = db.User.objects.create(id=f'other{i}', username=f'other{i}')
        db.ClassMembership.objects.create(classroom=cls, student=student)
        students.append(student)
    for i, state in enumerate(['PENDING', 'STUBBORN', 'BLOCKED']):
        db.WrongItem.objects.create(wrong_id=f'w{i}', student=students[i], classroom=cls, kp=course.kp, state=state, first_wrong_at=now, last_event_at=now)
    for i, days in enumerate([7, 7, 8]):
        db.Attempt.objects.create(attempt_id=f'boundary{i}', student=students[i], classroom=cls, question=course, answer=('B' if i < 2 else 'C'), is_correct=False, created_at=now-timedelta(days=days))
    kps = {kp.pk: kp for kp in db.KnowledgePoint.objects.filter(classroom=cls)}
    items = list(db.WrongItem.objects.filter(classroom=cls))
    attempts = [SimpleNamespace(kp_id=a.question.kp_id, student_id=a.student_id, q_id=a.question_id, answer=a.answer, is_correct=a.is_correct, created_at=a.created_at) for a in db.Attempt.objects.filter(classroom=cls).select_related('question')]
    expected = class_weakness(items, attempts, kps, cls.memberships.count(), PolicyConfig(), now=now)
    actual = DefaultReviewAndReportService().build_class_report(class_id=cls.pk)
    assert actual.kp_weakness == expected
    row = next(row for row in actual.kp_weakness if row['kp_id'] == course.kp_id)
    assert row['unresolved_count'] == 2 and row['stubborn_count'] == 1
    assert row['recent_wrong_rate'] == round(2 / cls.memberships.count(), 4)
    assert row['top_wrong_option'] == 'B' and row['top_wrong_count'] == 2

@pytest.mark.django_db
def test_student_history_aggregation_matches_reference(course):
    from types import SimpleNamespace
    from app.core.aggregate import student_weakness
    from app.core.schemas import PolicyConfig
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    now = timezone.now()
    db.Attempt.objects.bulk_create([db.Attempt(attempt_id=f'st{i}', student_id='s01', classroom_id='cls_01', question=course, answer='B', is_correct=i % 3 == 0, created_at=now) for i in range(50)])
    attempts = [SimpleNamespace(kp_id=a.question.kp_id, is_correct=a.is_correct, created_at=a.created_at) for a in db.Attempt.objects.filter(student_id='s01').select_related('question')]
    kps = {k.pk: k for k in db.KnowledgePoint.objects.filter(classroom_id='cls_01')}
    expected = student_weakness([], attempts, kps, PolicyConfig(), now=now)
    with CaptureQueriesContext(connection) as queries:
        actual, _ = DefaultReviewAndReportService.rank_student('s01', 'cls_01', PolicyConfig())
    assert actual == expected
    sql = [q['sql'] for q in queries if 'app_attempt' in q['sql']]
    assert len(sql) == 1 and 'GROUP BY' in sql[0].upper()

@pytest.mark.django_db
def test_history_document_filter_matches_fallback(course, client):
    doc = db.Document.objects.create(document_id='docx', classroom_id='cls_01', course_id='c1', file_type='pdf', version=1, original_name='x.pdf', stored_path='private/x.pdf', file_size=1, uploaded_by_id='t01')
    course.evidence = {}
    course.save()
    course.kp.sources = ['ignore', {}, {'document_id': doc.pk}]
    course.kp.save()
    db.Attempt.objects.create(attempt_id='doc-attempt', student_id='s01', classroom_id='cls_01', question=course, answer='A', is_correct=True, created_at=timezone.now())
    client.force_login(db.User.objects.get(pk='s01'))
    response = client.get('/student/classes/cls_01/history/', {'doc': 'docx'})
    assert response.status_code == 200 and [r['attempt_id'] for r in response.context['records']] == ['doc-attempt']
