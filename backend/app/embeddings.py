import asyncio
import hashlib
import math
import re
from collections import Counter
from typing import Any

import structlog

log: Any = structlog.get_logger("gateway.embeddings")

_STOP = frozenset(
    "a an the is are was were be been being what which who whom when where why how "
    "of in on at to for with by from as and or but if then than so such into about "
    "i you he she it we they me him her us them my your his its our their this that "
    "these those do does did can could should would will shall may might please "
    "s t don".split()
)
_TOKEN = re.compile(r"[a-z0-9]+")


def _stem(w: str) -> str:
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 5 and w.endswith("ing"):
        return w[:-3]
    if len(w) > 4 and w.endswith("ed"):
        return w[:-2]
    if len(w) > 3 and w.endswith("es"):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def tokenize(text: str) -> list[str]:
    toks = [_stem(t) for t in _TOKEN.findall(text.lower())]
    kept = [t for t in toks if t not in _STOP and len(t) > 1]
    return kept if kept else toks


def hashed_embedding(text: str, dim: int = 384) -> list[float]:
    """Deterministic signed-hash TF vector over unigrams + bigrams.

    Stopword removal + light stemming make near-identical paraphrases land
    at high cosine while unrelated prompts stay low.
    """
    toks = tokenize(text)
    features: Counter[str] = Counter()
    weights: dict[str, float] = {}
    for t in toks:
        features[t] += 1
        weights[t] = 1.0
    for a, b in zip(toks, toks[1:], strict=False):
        key = f"{a} {b}"
        features[key] += 1
        weights[key] = 0.1
    vec = [0.0] * dim
    # Spread each feature over several signed hash positions: a single
    # position makes short prompts vulnerable to one large hash collision
    # (spurious cosine ~0.35); multi-projection keeps unrelated prompts
    # near-orthogonal (dot std ~1/sqrt(dim)) while overlap is preserved.
    # 48 projections (was 12): with 12, hash-collision noise pulled the
    # near-identical pair "capital of France" / "capital city of France"
    # to cosine 0.778, below the 0.80 L2 threshold used by clients;
    # 48 projections + bigram weight 0.1 puts it at ~0.82 while unrelated
    # prompts stay near 0.
    projections = 48
    for feat, count in features.items():
        scale = weights[feat] * (1.0 + math.log(count)) / math.sqrt(projections)
        for i in range(projections):
            digest = hashlib.sha256(f"{i}:{feat}".encode()).digest()
            idx = int.from_bytes(digest[:4], "big") % dim
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            vec[idx] += sign * scale
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:
        return vec
    return [v / norm for v in vec]


def cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


class EmbeddingService:
    """fastembed (BAAI/bge-small-en-v1.5) if importable, else hashed fallback."""

    def __init__(self, dim: int = 384) -> None:
        self.dim = dim
        self.mode = "hashed-ngram-384"
        self._model: Any = None
        self._tried = False

    def _try_fastembed(self) -> None:
        self._tried = True
        try:
            from fastembed import TextEmbedding

            self._model = TextEmbedding(model_name="BAAI/bge-small-en-v1.5")
            self.mode = "fastembed:BAAI/bge-small-en-v1.5"
        except Exception:
            self._model = None
            self.mode = "hashed-ngram-384"

    def _embed_sync(self, text: str) -> list[float]:
        if not self._tried:
            self._try_fastembed()
        if self._model is not None:
            vec = next(iter(self._model.embed([text])))
            out = [float(v) for v in vec]
            norm = math.sqrt(sum(v * v for v in out)) or 1.0
            return [v / norm for v in out]
        return hashed_embedding(text, self.dim)

    async def embed(self, text: str) -> list[float]:
        return await asyncio.to_thread(self._embed_sync, text)
