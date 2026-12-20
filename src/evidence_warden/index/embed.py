"""Batch, cache and retry embedding calls (spec, B7). The model call itself is `llm.embed`."""

import hashlib
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from evidence_warden.db.models import EMBED_DIM
from evidence_warden.llm import Embeddings, InputType, TransientModelError

MAX_BATCH_TEXTS = 96
MAX_BATCH_TOKENS = 80_000
CHARS_PER_TOKEN = 3  # conservative for code; only used to size batches
MAX_ATTEMPTS = 6
MAX_BACKOFF_S = 60.0

EmbedFn = Callable[[Sequence[str], InputType], Embeddings]


class EmbeddingStore(Protocol):
    def get_many(self, keys: Sequence[str]) -> Mapping[str, list[float]]: ...

    def put_many(self, rows: Sequence[tuple[str, str, InputType, list[float]]]) -> None: ...


class MemoryStore:
    """An in-process cache, for tests and one-off queries."""

    def __init__(self) -> None:
        self.rows: dict[str, list[float]] = {}

    def get_many(self, keys: Sequence[str]) -> Mapping[str, list[float]]:
        return {k: self.rows[k] for k in keys if k in self.rows}

    def put_many(self, rows: Sequence[tuple[str, str, InputType, list[float]]]) -> None:
        for key, _model, _input_type, vector in rows:
            self.rows[key] = vector


@dataclass
class EmbedStats:
    texts: int = 0
    cached: int = 0
    calls: int = 0
    tokens: int = 0
    retries: int = 0


def cache_key(model: str, input_type: str, text: str) -> str:
    return hashlib.sha256(f"{model}\0{input_type}\0{text}".encode()).hexdigest()


def batches(texts: Sequence[str]) -> list[list[int]]:
    """Group text indices so each request stays under the text and token limits."""
    out: list[list[int]] = []
    current: list[int] = []
    tokens = 0
    for i, text in enumerate(texts):
        estimate = max(1, len(text) // CHARS_PER_TOKEN)
        if current and (len(current) >= MAX_BATCH_TEXTS or tokens + estimate > MAX_BATCH_TOKENS):
            out.append(current)
            current, tokens = [], 0
        current.append(i)
        tokens += estimate
    if current:
        out.append(current)
    return out


class CachedEmbedder:
    def __init__(
        self,
        embed_fn: EmbedFn,
        model: str,
        store: EmbeddingStore,
        *,
        sleep: Callable[[float], None] = time.sleep,
        dim: int = EMBED_DIM,
    ) -> None:
        self.embed_fn = embed_fn
        self.model = model
        self.store = store
        self.sleep = sleep
        self.dim = dim
        self.stats = EmbedStats()

    def embed(self, texts: Sequence[str], input_type: InputType) -> list[list[float]]:
        keys = [cache_key(self.model, input_type, t) for t in texts]
        found = dict(self.store.get_many(sorted(set(keys))))
        self.stats.texts += len(texts)
        self.stats.cached += sum(1 for k in keys if k in found)

        missing: dict[str, str] = {}
        for key, text in zip(keys, texts, strict=True):
            if key not in found:
                missing.setdefault(key, text)
        missing_keys = list(missing)
        missing_texts = [missing[k] for k in missing_keys]
        for batch in batches(missing_texts):
            result = self._call([missing_texts[i] for i in batch], input_type)
            rows = []
            for i, vector in zip(batch, result.vectors, strict=True):
                if len(vector) != self.dim:
                    raise ValueError(f"embedding has {len(vector)} dimensions, expected {self.dim}")
                found[missing_keys[i]] = vector
                rows.append((missing_keys[i], self.model, input_type, vector))
            self.store.put_many(rows)  # saved per batch: a failed run keeps what it paid for
        return [found[k] for k in keys]

    def embed_one(self, text: str, input_type: InputType) -> list[float]:
        return self.embed([text], input_type)[0]

    def _call(self, texts: list[str], input_type: InputType) -> Embeddings:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                result = self.embed_fn(texts, input_type)
            except TransientModelError:
                if attempt == MAX_ATTEMPTS:
                    raise
                self.stats.retries += 1
                self.sleep(min(MAX_BACKOFF_S, 2.0**attempt))
                continue
            self.stats.calls += 1
            self.stats.tokens += result.tokens
            return result
        raise AssertionError("unreachable")
