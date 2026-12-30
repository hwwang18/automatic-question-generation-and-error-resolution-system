"""TC-P2-08-04：从教师入口直接加载交付候选的三个新增模板。"""

import pytest
from django.core.management import call_command

from app.db.models import User


@pytest.mark.django_db
def test_teacher_delivery_pages(demo_mode, client):
    call_command("seed_demo", verbosity=0)
    client.force_login(User.objects.get(username="t01"))
    for url, template in (
        ("/teacher/classes/new/", "teacher/create_class.html"),
        ("/teacher/classes/cls_01/manage/", "teacher/manage_class.html"),
        ("/teacher/register/", "teacher/register.html"),
    ):
        response = client.get(url)
        assert response.status_code == 200, url
        assert template in {item.name for item in response.templates}, url

    admin = User.objects.create_user(
        username="admin", password="x", role="student",
        is_staff=True, is_superuser=True,
    )
    client.force_login(admin)
    response = client.get("/teacher/register/teacher/")
    assert response.status_code == 200
    assert "teacher/register.html" in {item.name for item in response.templates}
