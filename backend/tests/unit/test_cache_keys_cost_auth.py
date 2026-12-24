# ruff: noqa: S101  (asserts are the test mechanism)
import hashlib

import pytest
from pydantic import ValidationError

from app.auth import generate_key, hash_key, token_matches
from app.config import Settings
from app.routes import (
    COST_TABLE,
    DEFAULT_COST,
    cost_usd,
    l1_key,
    namespace_of,
    primary_provider,
    provider_chain,
)
from app.schemas import ChatRequest, Message


def body(prompt: str = "Hello world", **kw: object) -> ChatRequest:
    messages = kw.pop("messages", [{"role": "user", "content": prompt}])
    return ChatRequest(model=kw.pop("model", "mock-llm"), messages=messages, **kw)  # type: ignore[arg-type]


# --- namespace / L1 key ----------------------------------------------------

def test_namespace_separates_tenant_model_temperature_system() -> None:
    base = namespace_of("tenant-a", body())
    assert namespace_of("tenant-b", body()) != base
    assert namespace_of("tenant-a", body(model="gpt-4o-mini")) != base
    assert namespace_of("tenant-a", body(temperature=0.0)) != namespace_of(
        "tenant-a", body(temperature=0.9)
    )
    with_system = body(
        messages=[
            {"role": "system", "content": "Be terse."},
            {"role": "user", "content": "Hello world"},
        ]
    )
    other_system = body(
        messages=[
            {"role": "system", "content": "Be verbose."},
            {"role": "user", "content": "Hello world"},
        ]
    )
    assert namespace_of("tenant-a", with_system) != base
    assert namespace_of("tenant-a", with_system) != namespace_of("tenant-a", other_system)


def test_temperature_bucket_rounds_to_one_decimal() -> None:
    assert namespace_of("t", body(temperature=0.71)) == namespace_of(
        "t", body(temperature=0.74)
    )
    assert namespace_of("t", body(temperature=0.74)) != namespace_of(
        "t", body(temperature=0.76)
    )


def test_l1_key_whitespace_normalized_case_sensitive() -> None:
    ns = namespace_of("t", body())
    assert l1_key(ns, body("Hello   world")) == l1_key(ns, body("  Hello world "))
    assert l1_key(ns, body("Hello\n\tworld")) == l1_key(ns, body("Hello world"))
    assert l1_key(ns, body("hello world")) != l1_key(ns, body("Hello world"))
    assert l1_key(ns, body("Hello world!")) != l1_key(ns, body("Hello world"))


def test_l1_key_depends_on_namespace_and_roles() -> None:
    a = body()
    assert l1_key("ns-1", a) != l1_key("ns-2", a)
    as_assistant = body(messages=[{"role": "assistant", "content": "Hello world"}])
    assert l1_key("ns-1", a) != l1_key("ns-1", as_assistant)
    # sha256 hex digest shape
    key = l1_key("ns-1", a)
    assert len(key) == 64 and all(c in "0123456789abcdef" for c in key)


# --- cost table --------------------------------------------------------------

def test_cost_math_known_models() -> None:
    for model, (p, c) in COST_TABLE.items():
        assert cost_usd(model, 1000, 1000) == pytest.approx(p + c)
        assert cost_usd(model, 0, 0) == 0.0
        assert cost_usd(model, 500, 0) == pytest.approx(0.5 * p)
        assert cost_usd(model, 0, 2000) == pytest.approx(2 * c)


def test_cost_unknown_model_uses_default() -> None:
    p, c = DEFAULT_COST
    assert cost_usd("some-unknown-model", 1000, 1000) == pytest.approx(p + c)


def test_cost_scales_linearly() -> None:
    assert cost_usd("gpt-4o-mini", 200, 100) == pytest.approx(
        2 * cost_usd("gpt-4o-mini", 100, 50)
    )


# --- provider routing --------------------------------------------------------

@pytest.mark.parametrize(
    "model,provider",
    [
        ("mock-llm", "mock"),
        ("gpt-4o-mini", "openai"),
        ("o1-preview", "openai"),
        ("o3-mini", "openai"),
        ("gemini-1.5-flash", "gemini"),
        ("llama-3.1-8b-instant", "groq"),
        ("mixtral-8x7b", "groq"),
        ("gemma-2-9b", "groq"),
        ("some-local-model", "generic"),
    ],
)
def test_primary_provider(model: str, provider: str) -> None:
    assert primary_provider(model) == provider


def test_provider_chain_mock_fallback_toggle() -> None:
    from types import SimpleNamespace

    on = SimpleNamespace(settings=Settings(allow_mock_fallback=True))
    off = SimpleNamespace(settings=Settings(allow_mock_fallback=False))
    assert provider_chain(on, "gpt-4o-mini") == ["openai", "mock"]  # type: ignore[arg-type]
    assert provider_chain(off, "gpt-4o-mini") == ["openai"]  # type: ignore[arg-type]
    assert provider_chain(on, "mock-llm") == ["mock"]  # type: ignore[arg-type]


# --- auth --------------------------------------------------------------------

def test_hash_key_is_sha256_hex_and_deterministic() -> None:
    assert hash_key("sk-abc") == hashlib.sha256(b"sk-abc").hexdigest()
    assert hash_key("sk-abc") == hash_key("sk-abc")
    assert hash_key("sk-abc") != hash_key("sk-abd")
    assert "sk-abc" not in hash_key("sk-abc")


def test_generate_key_shape_and_uniqueness() -> None:
    keys = {generate_key() for _ in range(50)}
    assert len(keys) == 50
    assert all(k.startswith("sk-") and len(k) > 20 for k in keys)


def test_token_matches() -> None:
    assert token_matches("secret", "secret") is True
    assert token_matches("wrong", "secret") is False
    assert token_matches(None, "secret") is False
    assert token_matches("", "secret") is False


def test_message_schema_roles() -> None:
    assert Message(role="user", content="hi").role == "user"
    with pytest.raises(ValidationError):
        Message(role="narrator", content="hi")  # type: ignore[arg-type]
