"""Opt-in TC-P1-04-02 load check. Use a dedicated DJANGO_TEST_DB_PATH.

RUN_R4_LOAD=1 python -m pytest -s -o addopts= -p no:cacheprovider tests/test_r4_load.py
"""
import math
import os
import platform
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from django.db import close_old_connections, connection
from django.test import Client

from app.core.llm import MockLLM
from app.core.orchestrator import DefaultSubmissionOrchestrator
from app.db import models as db

pytestmark = [pytest.mark.django_db(transaction=True),
              pytest.mark.skipif(os.getenv('RUN_R4_LOAD') != '1', reason='15-second isolated load test is opt-in')]


def p95(values):
    return sorted(values)[max(0, math.ceil(len(values) * .95) - 1)]


def test_30_students_feedback_does_not_block_grading(demo_mode, settings, monkeypatch, tmp_path):
    assert os.getenv('DJANGO_TEST_DB_PATH'), 'Set DJANGO_TEST_DB_PATH to an isolated test database'
    assert Path(connection.settings_dict['NAME']).resolve() == Path(os.environ['DJANGO_TEST_DB_PATH']).resolve()
    settings.PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']
    settings.TRACE_DIR = tmp_path / 'trace'
    call_command('seed_demo', stdout=StringIO())
    classroom = db.Classroom.objects.get(pk='cls_01')
    teacher = db.User.objects.get(pk='t01')
    document = db.Document.objects.create(document_id='load-doc', classroom=classroom,
        course=classroom.course, file_type='pdf', version=1, original_name='load.pdf',
        stored_path='isolated/load.pdf', file_size=1, uploaded_by=teacher)
    text = '训练误差低但验证误差高代表过拟合。'
    db.DocumentBlock.objects.create(document=document, page=1, block_id='p1-b1', raw_text=text, norm_text=text)
    source = {'document_id': 'load-doc', 'page': 1, 'block_id': 'p1-b1', 'start': 0,
              'end': len(text), 'quote': text, 'match': 'exact'}
    kp = db.KnowledgePoint.objects.create(kp_id='load-kp', course=classroom.course,
        classroom=classroom, title='过拟合', summary=text, sources=[source], difficulty=.5)
    question = db.Question.objects.create(q_id='load-q', kp=kp, stem='什么是过拟合？',
        answer='A', evidence=source, difficulty=.5)
    for index, option in enumerate('ABCD'):
        db.QuestionOption.objects.create(question=question, option_id=option, text=option, order=index)
    users = []
    clients = []
    for i in range(30):
        user = db.User.objects.create_user(id=f'load-{i}', username=f'load-{i}', password='unused', role='student')
        db.ClassMembership.objects.create(classroom=classroom, student=user)
        client = Client()
        client.force_login(user)
        users.append(user)
        clients.append(client)
    active = threading.Event()
    model_threads = []
    student_responses = []
    class SlowLLM(MockLLM):
        def generate_json(self, **kwargs):
            if kwargs["module"] == "A3":
                model_threads.append(threading.current_thread().name)
                active.set()
                time.sleep(15)
            return super().generate_json(**kwargs)
    service = DefaultSubmissionOrchestrator(llm=SlowLLM(responses={
        'A3': {'misconception': '只看训练误差', 'why_wrong': '验证误差很高',
               'evidence': text, 'contrast': '比较训练和验证误差', 'hint': '对照两组误差'},
        'A2': {'question': {'stem': '模型训练误差低而验证误差高属于哪种现象？',
               'answer': 'A', 'evidence_quote': text, 'difficulty': .5,
               'options': [{'id': 'A', 'text': '过拟合', 'why_wrong': None},
                           {'id': 'B', 'text': '欠拟合', 'why_wrong': '训练误差低'},
                           {'id': 'C', 'text': '归一化', 'why_wrong': '这是预处理'},
                           {'id': 'D', 'text': '交叉验证', 'why_wrong': '这是评估方法'}]}}
    }))
    import app.ui.student as views
    monkeypatch.setattr(views, 'submission_orchestrator', service)
    results = []
    errors = []
    def student(index):
        try:
            response = clients[index].post('/student/classes/cls_01/questions/load-q/submit/',
                {'selected_option': 'B', 'attempt_id': f'load-wrong-{index}', 'latency_s': '1'})
            student_responses.append(('submit', response.status_code))
            if response.status_code != 200:
                errors.append(('submit', response.status_code))
                return
            response = clients[index].post(f'/student/classes/cls_01/attempts/load-wrong-{index}/followup/', HTTP_HX_REQUEST='true')
            student_responses.append(('feedback', response.status_code))
            expected = 202
            if response.status_code != expected: errors.append(('feedback', response.status_code))
        except Exception as exc:
            errors.append(('student', type(exc).__name__, str(exc)))
        finally:
            close_old_connections()
    def probe(index, kind, arrival):
        try:
            client = Client()
            client.cookies = clients[index].cookies.copy()
            if kind == 'home': response = client.get('/student/')
            else: response = client.post('/student/classes/cls_01/questions/load-q/submit/',
                {'selected_option': 'A', 'attempt_id': f'load-correct-{index}', 'latency_s': '1'})
            results.append((kind, time.perf_counter() - arrival, response.status_code))
        except Exception as exc:
            errors.append(('probe', kind, type(exc).__name__, str(exc)))
        finally:
            close_old_connections()
    stop = threading.Event()
    def online_worker():
        from app.worker.online import run_once
        try:
            while not stop.is_set():
                if not run_once(service=service): stop.wait(.05)
        except Exception as exc:
            worker_errors.append((type(exc).__name__, str(exc)))
        finally:
            close_old_connections()
    worker_errors = []
    workers = [threading.Thread(target=online_worker, daemon=True) for _ in range(2)]
    for worker in workers:
        worker.start()
    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            jobs = [pool.submit(student, i) for i in range(30)]
            if not active.wait(30):
                errors.append(('model', 'never invoked'))
            probes = [pool.submit(probe, i, kind, time.perf_counter())
                      for i in range(10) for kind in ('home', 'grade')]
            for future in as_completed(jobs + probes, timeout=150):
                future.result()
            assert db.Attempt.objects.filter(is_correct=False).count() == 30
            assert db.OnlineJob.objects.count() == 30
            assert not db.Feedback.objects.exists()
    finally:
        stop.set()
        for worker in workers:
            worker.join(timeout=55)
            if worker.is_alive():
                errors.append(('worker', 'did not stop'))
        if worker_errors:
            errors.append(('worker', worker_errors))
        assert model_threads and set(model_threads) <= {w.name for w in workers}
    home = [duration for kind, duration, code in results if kind == 'home' and code == 200]
    grade = [duration for kind, duration, code in results if kind == 'grade' and code == 200]
    failures = len(errors) + sum(code != 200 for kind, _, code in results)
    total = 30 * 2 + 20
    print(f'R4_LOAD platform={platform.platform()} python={platform.python_version()} db=SQLite clients=30 web_threads=6 probe_requests=20 slow_model=15s home_n={len(home)} grade_n={len(grade)} home_p95={p95(home) if home else None} grade_p95={p95(grade) if grade else None} failures={failures}/{total} errors={errors}')
    assert not failures
    assert len(student_responses) == 60
    assert len(home) == len(grade) == 10
    assert p95(home) <= 1.0 and p95(grade) <= .5
