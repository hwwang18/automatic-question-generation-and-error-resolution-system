"""DeepSeek / Mock LLM 客户端单测：JSON 模式、重试、Trace、离线降级。"""

from __future__ import annotations

import json

import httpx
import pytest

from app.core.llm import (
    DeepSeekClient,
    LLMError,
    MockLLM,
    build_llm_client,
    parse_json_object,
)
from app.core.trace import InMemoryTraceLogger


def _chat_response(content: object, *, tokens: int = 123) -> httpx.Response:
    body = {
        "choices": [{"message": {"content": json.dumps(content, ensure_ascii=False)}}],
        "usage": {"total_tokens": tokens},
    }
    return httpx.Response(200, json=body)


def _client(handler, *, trace=None, retries: int = 1) -> DeepSeekClient:
    transport = httpx.MockTransport(handler)
    http = httpx.Client(transport=transport, base_url="https://api.deepseek.com")
    return DeepSeekClient(
        api_key="test-key",
        trace=trace or InMemoryTraceLogger(),
        http_client=http,
        sleep=lambda _seconds: None,
        max_retries=retries,
    )


def test_generate_json_success_and_trace() -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        captured["auth"] = request.headers.get("authorization")
        return _chat_response({"questions": [{"stem": "题干"}]}, tokens=88)

    trace = InMemoryTraceLogger()
    client = _client(handler, trace=trace)
    result = client.generate_json(
        module="A2",
        prompt_version="A2_v1",
        system_prompt="system",
        user_prompt="user",
        temperature=0.8,
        run_id="run_test",
    )

    assert result == {"questions": [{"stem": "题干"}]}
    assert captured["body"]["response_format"] == {"type": "json_object"}
    assert captured["body"]["temperature"] == 0.8
    assert captured["body"]["messages"][0] == {"role": "system", "content": "system"}
    assert captured["auth"] == "Bearer test-key"

    record = trace.records[0]
    assert record.module == "LLM:A2"
    assert record.prompt_version == "A2_v1"
    assert record.tokens == 88
    assert record.validation == "ok"
    assert record.cost > 0


def test_retry_once_then_success() -> None:
    responses = [httpx.Response(500, text="upstream error"), _chat_response({"ok": True})]
    trace = InMemoryTraceLogger()
    client = _client(lambda request: responses.pop(0), trace=trace)

    assert client.generate_json(
        module="A1", prompt_version="A1_v1", system_prompt="s", user_prompt="u"
    ) == {"ok": True}

    assert [record.validation for record in trace.records] == ["retry", "ok"]


def test_retry_exhausted_raises_llm_error() -> None:
    trace = InMemoryTraceLogger()
    client = _client(lambda request: httpx.Response(500, text="boom"), trace=trace)

    with pytest.raises(LLMError):
        client.generate_json(
            module="A2", prompt_version="A2_v1", system_prompt="s", user_prompt="u"
        )

    assert [record.validation for record in trace.records] == ["retry", "error"]


def test_non_retryable_4xx_does_not_retry() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(401, text="invalid api key")

    client = _client(handler)
    with pytest.raises(LLMError):
        client.generate_json(
            module="A3", prompt_version="A3_v1", system_prompt="s", user_prompt="u"
        )
    assert calls["count"] == 1


def test_invalid_json_is_retried() -> None:
    responses = [
        httpx.Response(200, json={"choices": [{"message": {"content": "不是 JSON"}}]}),
        _chat_response({"ok": True}),
    ]
    client = _client(lambda request: responses.pop(0))
    assert client.generate_json(
        module="A4", prompt_version="A4_v1", system_prompt="s", user_prompt="u"
    ) == {"ok": True}


def test_parse_json_object_handles_fences_and_arrays() -> None:
    assert parse_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_object('[{"title": "x"}]') == {"items": [{"title": "x"}]}
    with pytest.raises(Exception):
        parse_json_object('"plain string"')
    with pytest.raises(Exception):
        parse_json_object("")


def test_mock_llm_returns_configured_responses_and_traces() -> None:
    trace = InMemoryTraceLogger()
    llm = MockLLM({"A2": {"questions": []}}, trace=trace)

    assert llm.generate_json(
        module="A2", prompt_version="A2_v1", system_prompt="s", user_prompt="u"
    ) == {"questions": []}
    assert llm.calls[0]["module"] == "A2"
    assert trace.records[0].validation == "mock"


def test_build_llm_client_mock_mode_and_api_guard(monkeypatch) -> None:
    monkeypatch.setenv("LLM_MODE", "mock")
    client = build_llm_client(trace=InMemoryTraceLogger())
    assert isinstance(client, MockLLM)

    monkeypatch.setenv("LLM_MODE", "api")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(
        "app.core.llm._setting",
        lambda name, default=None: "" if name == "DEEPSEEK_API_KEY" else default,
    )
    with pytest.raises(LLMError):
        build_llm_client(trace=InMemoryTraceLogger())


def test_build_llm_client_auto_degrades_without_key(monkeypatch) -> None:
    monkeypatch.setenv("LLM_MODE", "auto")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr("app.core.llm._setting", lambda name, default=None: "" if name == "DEEPSEEK_API_KEY" else default)
    assert isinstance(build_llm_client(trace=InMemoryTraceLogger()), MockLLM)
