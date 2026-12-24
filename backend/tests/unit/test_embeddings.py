# ruff: noqa: S101  (asserts are the test mechanism)
import math
import sys
import types

import pytest

from app.embeddings import (
    EmbeddingService,
    _stem,
    cosine,
    hashed_embedding,
    tokenize,
)


def test_deterministic() -> None:
    a = hashed_embedding("What is the capital of France?")
    b = hashed_embedding("What is the capital of France?")
    assert a == b


def test_dimension_and_normalized() -> None:
    vec = hashed_embedding("semantic caching gateway", dim=384)
    assert len(vec) == 384
    assert math.sqrt(sum(v * v for v in vec)) == pytest.approx(1.0, abs=1e-9)
    assert len(hashed_embedding("hello world", dim=64)) == 64


def test_identical_cosine_is_one() -> None:
    vec = hashed_embedding("What is the capital of France?")
    assert cosine(vec, vec) == pytest.approx(1.0, abs=1e-9)


def test_paraphrase_cosine_beats_unrelated_and_clears_080() -> None:
    base = hashed_embedding("What is the capital of France?")
    paraphrase = hashed_embedding("What is the capital city of France?")
    unrelated = hashed_embedding("How do I bake sourdough bread at home?")
    assert cosine(base, paraphrase) >= 0.80
    assert cosine(base, paraphrase) > cosine(base, unrelated)
    assert cosine(base, unrelated) < 0.5


def test_empty_and_stopword_only_text() -> None:
    # tokenize falls back to raw tokens when everything is a stopword;
    # truly empty text yields the zero vector (norm guard).
    assert hashed_embedding("") == [0.0] * 384
    vec = hashed_embedding("what is the")
    assert math.sqrt(sum(v * v for v in vec)) == pytest.approx(1.0, abs=1e-9)


def test_tokenize_stems_and_drops_stopwords() -> None:
    assert tokenize("What is the capital of France?") == ["capital", "france"]
    assert "city" in tokenize("capital city")
    assert tokenize("") == []


@pytest.mark.parametrize(
    "word,stem",
    [
        ("cities", "city"),
        ("running", "runn"),
        ("cached", "cach"),
        ("classes", "class"),
        ("prompts", "prompt"),
        ("class", "class"),  # ends in ss, untouched
        ("cat", "cat"),
    ],
)
def test_stem(word: str, stem: str) -> None:
    assert _stem(word) == stem


def test_cosine_edge_cases() -> None:
    assert cosine([], []) == 0.0
    assert cosine([1.0, 0.0], [1.0]) == 0.0  # length mismatch
    assert cosine([0.0, 0.0], [1.0, 0.0]) == 0.0  # zero norm
    assert cosine([1.0, 0.0], [0.0, 1.0]) == 0.0  # orthogonal
    assert cosine([2.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)


async def test_embedding_service_hashed_fallback() -> None:
    svc = EmbeddingService(384)
    vec = await svc.embed("What is the capital of France?")
    assert svc.mode == "hashed-ngram-384"  # fastembed not installed in test env
    assert vec == hashed_embedding("What is the capital of France?", 384)


async def test_embedding_service_fastembed_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inject a fake fastembed module: service must use + normalize it."""

    class FakeTextEmbedding:
        def __init__(self, model_name: str) -> None:
            self.model_name = model_name

        def embed(self, texts: list[str]):  # type: ignore[no-untyped-def]
            assert texts and isinstance(texts[0], str)
            yield [3.0, 4.0] + [0.0] * 382  # norm 5 -> normalized below

    fake = types.ModuleType("fastembed")
    fake.TextEmbedding = FakeTextEmbedding  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fastembed", fake)

    svc = EmbeddingService(384)
    vec = await svc.embed("anything")
    assert svc.mode == "fastembed:BAAI/bge-small-en-v1.5"
    assert vec[0] == pytest.approx(0.6)
    assert vec[1] == pytest.approx(0.8)
    # second call reuses the loaded model (no re-try)
    assert await svc.embed("again") == vec
