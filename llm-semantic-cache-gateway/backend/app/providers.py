import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from app.schemas import Message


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


class MockProvider:
    name = "mock"

    def __init__(self, latency_ms: int = 120) -> None:
        self.latency_ms = latency_ms
        self.chaos_enabled = False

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


class OpenAICompatibleProvider:
    """OpenAI, Groq and any generic OpenAI-compatible endpoint via httpx."""

    def __init__(self, name: str, base_url: str, api_key: str | None) -> None:
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.chaos_enabled = False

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
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(
                f"{self.base_url}/chat/completions",
                json=payload,
                headers={"Authorization": f"Bearer {self.api_key}"},
            )
        if resp.status_code != 200:
            raise ProviderError(self.name, f"upstream {resp.status_code}", resp.status_code)
        data: dict[str, Any] = resp.json()
        content = str(data["choices"][0]["message"]["content"])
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
        async with httpx.AsyncClient(timeout=60.0) as client:
            async with client.stream(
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
                    chunk: dict[str, Any] = json.loads(data)
                    choices: list[dict[str, Any]] = chunk.get("choices") or []
                    if choices:
                        delta: dict[str, Any] = choices[0].get("delta") or {}
                        text = delta.get("content")
                        if text:
                            yield str(text)


class GeminiProvider:
    name = "gemini"

    def __init__(self, api_key: str | None) -> None:
        self.api_key = api_key
        self.chaos_enabled = False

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
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent"
        )
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(url, json=payload,
                                     headers={"x-goog-api-key": self.api_key or ""})
        if resp.status_code != 200:
            raise ProviderError(self.name, f"upstream {resp.status_code}", resp.status_code)
        data: dict[str, Any] = resp.json()
        parts: list[dict[str, Any]] = data["candidates"][0]["content"]["parts"]
        content = "".join(str(p.get("text", "")) for p in parts)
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
