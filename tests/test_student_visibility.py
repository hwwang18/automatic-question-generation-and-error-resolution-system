"""TC-P0-01-01～06，练习视图及本人已答历史的信息边界。"""

from tests.support import post_and_wait
import pytest

from app.db import models as db
from tests.test_access import seeded  # noqa: F401
from tests.test_ui_navigation_and_workbench import wb  # noqa: F401

ROOT = "/student/classes/cls_01/"


@pytest.fixture
def student(client, db):
    def get(url):
        response = client.get(url)
        assert response.status_code == 200
        return response.content.decode()

    return get


def test_q07_preserves_option_without_repeating_hint(seeded, client, student):
    client.force_login(seeded["s01"])
    q = seeded["question"]
    html = student(f"{ROOT}questions/{q.pk}/")
    assert q.stem in html
    for option in q.options.all():
        assert html.count(option.text) == 1
        html = html.replace(option.text, "")
    assert "过拟合" not in html
    assert "过拟合" not in student(ROOT + "rail/")


def test_partial_keeps_number_and_state_without_title(wb, client, student):
    client.force_login(db.User.objects.get(pk="s01"))
    db.KnowledgePoint.objects.filter(pk=wb["kp2"].pk).update(title="未答标题哨兵")
    html = student(ROOT + "rail/?current=q_wb_2")
    assert "未答标题哨兵" not in html
    assert 'data-state="todo"' in html and 'aria-current="page">02</a>' in html
    assert "课件 02" in html and wb["doc2"].original_name not in html


def test_unanswered_metadata_hidden_in_raw_html_and_filters(wb, client, student):
    client.force_login(db.User.objects.get(pk="s01"))
    db.KnowledgePoint.objects.filter(pk=wb["kp2"].pk).update(title="未答标题哨兵")
    page = client.get(ROOT + "questions/q_wb_2/")
    assert page.status_code == 200
    html = page.content.decode()
    assert html.count('<input type="radio" name="selected_option"') == 4
    for marker in ("未答标题哨兵", "SECRET_WHY", "SECRET_QUOTE", "正确答案",
                   "correct_answer", "data-answer", '"answer"', " checked", "data-correct"):
        assert marker not in html
    assert "current_kp_title" not in page.context
    assert all("kp_title" not in item for item in page.context["rail"]["items"])
    for body in (html, student(ROOT), student("/student/"), student(ROOT + "history/")):
        assert wb["doc2"].original_name not in body and "未答标题哨兵" not in body


def test_variant_hides_source_and_answer_in_page_and_partial(wb, client, student):
    client.force_login(db.User.objects.get(pk="s01"))
    html = student(ROOT + "questions/q_wb_1_v/")
    assert wb["q1_v"].stem in html and 'value="va_wb_1"' in html
    for option in wb["q1_v"].options.all():
        assert option.text in html
    for body in (html, student(ROOT + "rail/?current=q_wb_1_v")):
        assert "变1" in body
        for marker in (wb["kp1"].title, wb["doc1"].original_name,
                       "SECRET_WHY", "SECRET_QUOTE", "正确答案", "混淆欠拟合与过拟合"):
            assert marker not in body


def test_submission_restores_personal_feedback_only(wb, client, student, settings):
    settings.LLM_MODE = "mock"
    client.force_login(db.User.objects.get(pk="s01"))
    response = client.post(ROOT + "questions/q_wb_2/submit/",
                           {"attempt_id": "visibility", "selected_option": "B"})
    assert response.status_code == 200
    assert post_and_wait(client, ROOT + "attempts/visibility/followup/").status_code == 200
    feedback = db.Feedback.objects.get(attempt_id="visibility")
    html = student(ROOT + "history/")
    for marker in (wb["kp2"].title, wb["doc2"].original_name, "B · L2正则化的作用-选项B",
                   "C · L2正则化的作用-选项C", feedback.misconception, feedback.hint):
        assert marker and marker in html
    client.force_login(db.User.objects.get(pk="s02"))
    other = student(ROOT + "history/")
    assert feedback.misconception not in other and wb["kp2"].title not in other


def test_same_kp_answered_sibling_does_not_label_next_question(wb, client, student):
    client.force_login(db.User.objects.get(pk="s01"))
    db.Question.objects.filter(pk=wb["q1_nr"].pk).update(status="active")
    history = student(ROOT + "history/")
    assert wb["kp1"].title in history and "混淆欠拟合与过拟合" in history
    for body in (student(ROOT + "questions/q_wb_1_nr/"), student(ROOT + "rail/")):
        assert "q_wb_1_nr" in body and "#attempt-att_wb_1" in body
        assert wb["kp1"].title not in body
        assert "混淆欠拟合与过拟合" not in body and "正确答案" not in body
