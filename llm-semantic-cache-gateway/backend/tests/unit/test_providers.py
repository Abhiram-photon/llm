# ruff: noqa: S101  (asserts are the test mechanism)
import json
from typing import Any

import httpx
import pytest

import app.providers as providers_mod
from app.providers import (
    GeminiProvider,
    MockProvider,
    OpenAICompatibleProvider,
    ProviderError,
    estimate_tokens,
)
from app.schemas import Message

MSGS = [Message(role="user", content="What is the capital of France?")]


def test_estimate_tokens() -> None:
    assert estimate_tokens("") == 1
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("a" * 40) == 10


def test_provider_error_attributes() -> None:
    err = ProviderError("openai", "boom", 503)
    assert err.provider == "openai"
    assert err.status == 503
    assert str(err) == "boom"
    assert ProviderError("mock", "x").status == 502


async def test_mock_provider_complete_and_stream() -> None:
    mock = MockProvider(latency_ms=1)
    result = await mock.complete("mock-llm", MSGS, 0.7, None)
    assert result.content == "Mock response to: What is the capital of France?"
    assert result.prompt_tokens > 0
    assert result.completion_tokens > 0
    chunks = [c async for c in mock.stream("mock-llm", MSGS, 0.7, None)]
    assert "".join(chunks).strip() == result.content


async def test_mock_provider_last_user_and_fallback_message() -> None:
    mock = MockProvider(latency_ms=0)
    msgs = [
        Message(role="system", content="Be terse."),
        Message(role="user", content="first"),
        Message(role="assistant", content="answer"),
        Message(role="user", content="second"),
    ]
    assert (await mock.complete("mock-llm", msgs, 0.0, None)).content.endswith("second")
    only_system = [Message(role="system", content="sys only")]
    assert (await mock.complete("mock-llm", only_system, 0.0, None)).content.endswith(
        "sys only"
    )


async def test_mock_provider_chaos() -> None:
    mock = MockProvider(latency_ms=0)
    mock.chaos_enabled = True
    with pytest.raises(ProviderError) as exc:
        await mock.complete("mock-llm", MSGS, 0.7, None)
    assert exc.value.provider == "mock"
    assert exc.value.status == 500
    with pytest.raises(ProviderError):
        [c async for c in mock.stream("mock-llm", MSGS, 0.7, None)]


def _install_mock_transport(
    monkeypatch: pytest.MonkeyPatch, handler: Any
) -> list[httpx.Request]:
    """Route providers' httpx.AsyncClient through a MockTransport."""
    seen: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        def recording(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return handler(request)

        kwargs["transport"] = httpx.MockTransport(recording)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(providers_mod.httpx, "AsyncClient", factory)
    return seen


async def test_openai_compatible_complete_success(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/chat/completions")
        assert request.headers["authorization"] == "Bearer test-key"
        payload = json.loads(request.content)
        assert payload["model"] == "gpt-4o-mini"
        assert payload["max_tokens"] == 64
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "Paris."}}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 3},
            },
        )

    seen = _install_mock_transport(monkeypatch, handler)
    provider = OpenAICompatibleProvider("openai", "https://example.test/v1/", "test-key")
    result = await provider.complete("gpt-4o-mini", MSGS, 0.2, 64)
    assert (result.content, result.prompt_tokens, result.completion_tokens) == ("Paris.", 11, 3)
    assert len(seen) == 1


async def test_openai_compatible_complete_usage_fallback_and_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [
        httpx.Response(200, json={"choices": [{"message": {"content": "Hi there"}}]}),
        httpx.Response(429, json={"error": "slow down"}),
    ]
    _install_mock_transport(monkeypatch, lambda req: responses.pop(0))
    provider = OpenAICompatibleProvider("groq", "https://example.test/v1", "k")
    result = await provider.complete("llama-3.1-8b-instant", MSGS, 0.7, None)
    assert result.prompt_tokens == estimate_tokens(MSGS[0].content)
    assert result.completion_tokens == estimate_tokens("Hi there")
    with pytest.raises(ProviderError) as exc:
        await provider.complete("llama-3.1-8b-instant", MSGS, 0.7, None)
    assert exc.value.status == 429


async def test_openai_compatible_guards() -> None:
    no_key = OpenAICompatibleProvider("openai", "https://example.test/v1", None)
    with pytest.raises(ProviderError) as exc:
        await no_key.complete("gpt-4o-mini", MSGS, 0.7, None)
    assert exc.value.status == 503
    chaos = OpenAICompatibleProvider("openai", "https://example.test/v1", "k")
    chaos.chaos_enabled = True
    with pytest.raises(ProviderError) as exc:
        await chaos.complete("gpt-4o-mini", MSGS, 0.7, None)
    assert exc.value.status == 500
    with pytest.raises(ProviderError):
        [c async for c in chaos.stream("gpt-4o-mini", MSGS, 0.7, None)]


async def test_openai_compatible_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    sse = (
        'data: {"choices":[{"delta":{"content":"Par"}}]}\n\n'
        ": keep-alive comment\n\n"
        'data: {"choices":[{"delta":{"content":"is."}}]}\n\n'
        'data: {"choices":[{"delta":{}}]}\n\n'
        "data: [DONE]\n\n"
    )
    _install_mock_transport(
        monkeypatch,
        lambda req: httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"}),
    )
    provider = OpenAICompatibleProvider("openai", "https://example.test/v1", "k")
    chunks = [c async for c in provider.stream("gpt-4o-mini", MSGS, 0.7, 32)]
    assert "".join(chunks) == "Paris."


async def test_openai_compatible_stream_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_mock_transport(monkeypatch, lambda req: httpx.Response(500, text="err"))
    provider = OpenAICompatibleProvider("openai", "https://example.test/v1", "k")
    with pytest.raises(ProviderError) as exc:
        [c async for c in provider.stream("gpt-4o-mini", MSGS, 0.7, None)]
    assert exc.value.status == 500


async def test_gemini_complete_success(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "gemini-1.5-flash:generateContent" in str(request.url)
        assert request.headers["x-goog-api-key"] == "g-key"
        payload = json.loads(request.content)
        assert payload["systemInstruction"]["parts"][0]["text"] == "Be terse."
        assert payload["generationConfig"]["maxOutputTokens"] == 16
        roles = [c["role"] for c in payload["contents"]]
        assert roles == ["user", "model", "user"]
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "Par"}, {"text": "is."}]}}],
                "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 2},
            },
        )

    _install_mock_transport(monkeypatch, handler)
    provider = GeminiProvider("g-key")
    msgs = [
        Message(role="system", content="Be terse."),
        Message(role="user", content="hi"),
        Message(role="assistant", content="hello"),
        Message(role="user", content="capital of France?"),
    ]
    result = await provider.complete("gemini-1.5-flash", msgs, 0.3, 16)
    assert (result.content, result.prompt_tokens, result.completion_tokens) == ("Paris.", 9, 2)
    chunks = [c async for c in provider.stream("gemini-1.5-flash", msgs, 0.3, 16)]
    assert "".join(chunks).strip() == "Paris."


async def test_gemini_error_and_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_mock_transport(monkeypatch, lambda req: httpx.Response(403, text="no"))
    provider = GeminiProvider("g-key")
    with pytest.raises(ProviderError) as exc:
        await provider.complete("gemini-1.5-flash", MSGS, 0.7, None)
    assert exc.value.status == 403

    with pytest.raises(ProviderError) as exc:
        await GeminiProvider(None).complete("gemini-1.5-flash", MSGS, 0.7, None)
    assert exc.value.status == 503
    chaos = GeminiProvider("g-key")
    chaos.chaos_enabled = True
    with pytest.raises(ProviderError) as exc:
        await chaos.complete("gemini-1.5-flash", MSGS, 0.7, None)
    assert exc.value.status == 500
