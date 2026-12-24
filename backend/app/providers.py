import asyncio
import json
import urllib.parse
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
import structlog

from app.schemas import Message

log: Any = structlog.get_logger("gateway.providers")

# One shared client per provider instance (connection pooling) instead of
# a new AsyncClient per request. Timeouts are split so a slow connect or
# a stalled pool cannot hold a request slot for the full read timeout.
_HTTP_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=10.0, pool=10.0)
_HTTP_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20)


class ProviderError(Exception):
    def __init__(self, provider: str, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.provider = provider
        self.status = status


@dataclass
class ProviderResult:
    content: str
    prompt_tokens: int
    completion_tokens: int


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _request_failed(provider: str, exc: Exception) -> ProviderError:
    # Log the transport detail server-side; never echo it to clients (it
    # can contain internal URLs / addresses).
    log.warning("provider_request_failed", provider=provider, error=str(exc))
    return ProviderError(provider, f"{provider} request failed", 502)


def _invalid_response(provider: str) -> ProviderError:
    return ProviderError(provider, f"{provider} returned an invalid response", 502)


class Provider(Protocol):
    name: str
    chaos_enabled: bool

    async def complete(
        self, model: str, messages: list[Message], temperature: float,
        max_tokens: int | None,
    ) -> ProviderResult: ...

    def stream(
        self, model: str, messages: list[Message], temperature: float,
        max_tokens: int | None,
    ) -> AsyncIterator[str]: ...

    async def aclose(self) -> None: ...


class MockProvider:
    name = "mock"

    def __init__(self, latency_ms: int = 120) -> None:
        self.latency_ms = latency_ms
        self.chaos_enabled = False

    async def aclose(self) -> None:
        return None

    async def complete(
        self, model: str, messages: list[Message], temperature: float,
        max_tokens: int | None,
    ) -> ProviderResult:
        if self.chaos_enabled:
            raise ProviderError(self.name, "chaos mode: mock provider forced failure", 500)
        await asyncio.sleep(self.latency_ms / 1000.0)
        last_user = next(
            (m.content for m in reversed(messages) if m.role == "user"),
            messages[-1].content if messages else "",
        )
        content = f"Mock response to: {last_user}"
        prompt = sum(estimate_tokens(m.content) for m in messages)
        return ProviderResult(content, prompt, estimate_tokens(content))

    async def stream(
        self, model: str, messages: list[Message], temperature: float,
        max_tokens: int | None,
    ) -> AsyncIterator[str]:
        result = await self.complete(model, messages, temperature, max_tokens)
        for word in result.content.split(" "):
            yield word + " "
            await asyncio.sleep(0.01)


class _SharedClientMixin:
    """Lazily-created shared httpx.AsyncClient, closed via aclose()."""

    name: str
    _client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=_HTTP_TIMEOUT, limits=_HTTP_LIMITS)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None


class OpenAICompatibleProvider(_SharedClientMixin):
    """OpenAI, Groq and any generic OpenAI-compatible endpoint via httpx."""

    def __init__(self, name: str, base_url: str, api_key: str | None) -> None:
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.chaos_enabled = False
        self._client: httpx.AsyncClient | None = None

    def _guard(self) -> None:
        if self.chaos_enabled:
            raise ProviderError(self.name, f"chaos mode: {self.name} forced failure", 500)
        if not self.api_key:
            raise ProviderError(self.name, f"{self.name} API key not configured", 503)

    async def complete(
        self, model: str, messages: list[Message], temperature: float,
        max_tokens: int | None,
    ) -> ProviderResult:
        self._guard()
        payload: dict[str, Any] = {
            "model": model,
            "messages": [m.model_dump() for m in messages],
            "temperature": temperature,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        try:
            resp = await self._get_client().post(
                f"{self.base_url}/chat/completions",
                json=payload,
                headers={"Authorization": f"Bearer {self.api_key}"},
            )
        except httpx.HTTPError as exc:
            raise _request_failed(self.name, exc) from exc
        if resp.status_code != 200:
            raise ProviderError(self.name, f"upstream {resp.status_code}", resp.status_code)
        try:
            data: dict[str, Any] = resp.json()
            content = str(data["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            log.warning("provider_invalid_response", provider=self.name, error=str(exc))
            raise _invalid_response(self.name) from exc
        usage: dict[str, Any] = data.get("usage") or {}
        prompt = int(usage.get("prompt_tokens") or sum(
            estimate_tokens(m.content) for m in messages))
        completion = int(usage.get("completion_tokens") or estimate_tokens(content))
        return ProviderResult(content, prompt, completion)

    async def stream(
        self, model: str, messages: list[Message], temperature: float,
        max_tokens: int | None,
    ) -> AsyncIterator[str]:
        self._guard()
        payload: dict[str, Any] = {
            "model": model,
            "messages": [m.model_dump() for m in messages],
            "temperature": temperature,
            "stream": True,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        try:
            async with self._get_client().stream(
                "POST", f"{self.base_url}/chat/completions", json=payload,
                headers={"Authorization": f"Bearer {self.api_key}"},
            ) as resp:
                if resp.status_code != 200:
                    raise ProviderError(self.name, f"upstream {resp.status_code}",
                                        resp.status_code)
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk: dict[str, Any] = json.loads(data)
                    except ValueError as exc:
                        raise _invalid_response(self.name) from exc
                    choices: list[dict[str, Any]] = chunk.get("choices") or []
                    if choices:
                        delta: dict[str, Any] = choices[0].get("delta") or {}
                        text = delta.get("content")
                        if text:
                            yield str(text)
        except httpx.HTTPError as exc:
            raise _request_failed(self.name, exc) from exc


class GeminiProvider(_SharedClientMixin):
    name = "gemini"

    def __init__(self, api_key: str | None) -> None:
        self.api_key = api_key
        self.chaos_enabled = False
        self._client: httpx.AsyncClient | None = None

    def _guard(self) -> None:
        if self.chaos_enabled:
            raise ProviderError(self.name, "chaos mode: gemini forced failure", 500)
        if not self.api_key:
            raise ProviderError(self.name, "gemini API key not configured", 503)

    async def complete(
        self, model: str, messages: list[Message], temperature: float,
        max_tokens: int | None,
    ) -> ProviderResult:
        self._guard()
        system = "\n".join(m.content for m in messages if m.role == "system")
        contents = [
            {"role": "model" if m.role == "assistant" else "user",
             "parts": [{"text": m.content}]}
            for m in messages if m.role != "system"
        ]
        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"temperature": temperature},
        }
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        if max_tokens is not None:
            payload["generationConfig"]["maxOutputTokens"] = max_tokens
        # The model id comes from the caller; quote it so it can never
        # escape the models/ path segment (query/fragment injection).
        quoted_model = urllib.parse.quote(model, safe="")
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{quoted_model}:generateContent"
        )
        try:
            resp = await self._get_client().post(
                url, json=payload, headers={"x-goog-api-key": self.api_key or ""}
            )
        except httpx.HTTPError as exc:
            raise _request_failed(self.name, exc) from exc
        if resp.status_code != 200:
            raise ProviderError(self.name, f"upstream {resp.status_code}", resp.status_code)
        try:
            data: dict[str, Any] = resp.json()
            parts: list[dict[str, Any]] = data["candidates"][0]["content"]["parts"]
            content = "".join(str(p.get("text", "")) for p in parts)
        except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
            log.warning("provider_invalid_response", provider=self.name, error=str(exc))
            raise _invalid_response(self.name) from exc
        usage: dict[str, Any] = data.get("usageMetadata") or {}
        prompt = int(usage.get("promptTokenCount") or sum(
            estimate_tokens(m.content) for m in messages))
        completion = int(usage.get("candidatesTokenCount") or estimate_tokens(content))
        return ProviderResult(content, prompt, completion)

    async def stream(
        self, model: str, messages: list[Message], temperature: float,
        max_tokens: int | None,
    ) -> AsyncIterator[str]:
        result = await self.complete(model, messages, temperature, max_tokens)
        for word in result.content.split(" "):
            yield word + " "
