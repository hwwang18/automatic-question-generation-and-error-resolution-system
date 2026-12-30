"""TC-P2-07: limited prompt, unbounded personal duplicate checks."""
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from app.core.budget import PromptBudget
from app.core.fingerprints import fingerprint
from app.db import models as db
from tests.test_variant_scheduling import flow, course, pending, SCOPE
from tests.support import question_payload


def seed_history(count, padding=""):
    wrong = db.WrongItem.objects.get()
    questions = []
    assignments = []
    for index in range(count):
        stem = f"历史场景{index:04d}如何判断？" + padding
        questions.append(db.Question(q_id=f"prior-{index}", kp_id=wrong.kp_id,
            variant_of_id="Q07", stem=stem, answer="A", scope_id="cls_01",
            stem_fingerprint=fingerprint(stem)))
        assignments.append(db.VariantAssignment(assignment_id=f"old-{index:04d}",
            wrong=wrong, consumed=True, revoked=True, question_id=f"prior-{index}"))
    db.Question.objects.bulk_create(questions)
    db.VariantAssignment.objects.bulk_create(assignments)


def generate(service, stem):
    service.llm.responses["A2"] = {
        "question": question_payload(stem=stem, quote="训练与验证")}
    service.complete_followup(**SCOPE, attempt_id="a0")
    return [call["user_prompt"] for call in service.llm.calls if call["module"] == "A2"]


def test_recent_twenty_and_novel_question(flow):
    seed_history(1000)
    with CaptureQueriesContext(connection) as queries:
        prompt, = generate(flow, "另一种新情境应怎样判断？")
    assert prompt.count("历史场景") == 20
    assert "历史场景0980" in prompt and "历史场景0999" in prompt
    assert "历史场景0979" not in prompt
    assert pending().count() == 1
    history = [q["sql"] for q in queries if 'SELECT "app_question"."stem"' in q["sql"]]
    assert history and all("LIMIT 20" in q for q in history)


@pytest.mark.parametrize("stem", ["历史场景0000如何判断？", "哪种情况是过拟合？"])
def test_reject_early_history_and_original(flow, stem):
    seed_history(25)
    prompts = generate(flow, stem)
    assert prompts and "历史场景0000" not in prompts[0]
    assert not pending().exists()


def test_shrink_long_history_before_request(flow):
    seed_history(20, "示例" * 500)
    flow.llm.budget = PromptBudget(8000, 1500)
    prompt, = generate(flow, "独立的新情境应如何判断？")
    assert 0 < prompt.count("历史场景") < 20
    assert "历史场景0019" in prompt and pending().exists()
