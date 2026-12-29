"""登录、登出与角色首页（成员乙）。"""

from __future__ import annotations

from django.conf import settings
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.forms import PasswordChangeForm
from django.core.exceptions import ValidationError
from django.shortcuts import redirect, render
from django.urls import NoReverseMatch, Resolver404, resolve, reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST

from app.auth.permissions import login_required_view


def _safe_next(request) -> str:
    candidate = request.POST.get("next") or request.GET.get("next") or ""
    if candidate and url_has_allowed_host_and_scheme(
        candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return ""


@sensitive_post_parameters("password")
@require_http_methods(["GET", "POST"])
def login_view(request):
    """``/login/``：访客显示表单；成功后按角色进入首页。"""
    if request.user.is_authenticated:
        return redirect(settings.LOGIN_REDIRECT_URL)

    error = ""
    username = ""
    next_url = _safe_next(request)

    if request.method == "POST":
        username = (request.POST.get("username") or "").strip()
        password = request.POST.get("password") or ""
        user = authenticate(request, username=username, password=password) if password.strip() else None
        if user is None:
            # 不建立会话；错误信息不区分「账号不存在」与「密码错误」
            error = "账号或密码错误，请重试。"
        else:
            login(request, user)
            if user.must_change_password:
                return redirect("password_change")
            if next_url:
                return redirect(next_url)
            return redirect(settings.LOGIN_REDIRECT_URL)

    context = {
        "error": error,
        "username": username,
        "next": next_url,
        "demo_hint": getattr(settings, "DEMO_LOGIN_HINT", ""),
    }
    return render(request, "auth/login.html", context)


@require_POST
def logout_view(request):
    """``/logout/``：注销会话并回到登录页（只接受 POST + CSRF）。"""
    logout(request)
    return redirect(settings.LOGIN_URL)


@login_required_view
def home(request):
    """``/``：已登录用户按角色分流到教师端/学生端。

    教师端/学生端页面由甲、丙实现。若对应模块尚未挂载路由，先渲染一个
    登录成功的中转页，避免本地联调时一登录就 404。
    """
    user = request.user
    target = "/teacher/" if getattr(user, "role", None) == "teacher" else "/student/"
    try:
        resolve(target)
    except (Resolver404, NoReverseMatch):
        return render(
            request,
            "auth/landing.html",
            {
                "role_label": "教师" if getattr(user, "role", None) == "teacher" else "学生",
                "target": target,
                "demo_hint": getattr(settings, "DEMO_LOGIN_HINT", ""),
            },
        )
    return redirect(target)


def require_password_change(get_response):
    def middleware(request):
        if (request.user.is_authenticated and request.user.must_change_password
                and request.path not in (reverse("password_change"), reverse("logout"))):
            return redirect("password_change")
        return get_response(request)
    return middleware


class ChangeForm(PasswordChangeForm):
    def clean_new_password1(self):
        password = self.cleaned_data["new_password1"]
        if self.user.check_password(password):
            raise ValidationError("新密码不能与原密码相同。")
        return password


@sensitive_post_parameters()
@login_required_view
@require_http_methods(["GET", "POST"])
def password_change(request):
    form = ChangeForm(request.user, request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        request.user.must_change_password = False
        user = form.save()
        update_session_auth_hash(request, user)
        return redirect(settings.LOGIN_REDIRECT_URL)
    return render(request, "auth/password_change.html", {"form": form})
