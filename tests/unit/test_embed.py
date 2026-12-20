"""Spec B7: batching, caching and retrying embedding calls (the model is faked)."""

from collections.abc import Sequence

import pytest

from evidence_warden.index.embed import (
    MAX_ATTEMPTS,
    MAX_BATCH_TEXTS,
    MAX_BATCH_TOKENS,
    CachedEmbedder,
    MemoryStore,
    batches,
    cache_key,
)
from evidence_warden.llm import Embeddings, InputType, TransientModelError

DIM = 4


class FakeModel:
    def __init__(self, failures: int = 0, dim: int = DIM) -> None:
        self.calls: list[tuple[list[str], InputType]] = []
        self.failures = failures
        self.dim = dim

    def __call__(self, texts: Sequence[str], input_type: InputType) -> Embeddings:
        if self.failures:
            self.failures -= 1
            raise TransientModelError("429 rate limited")
        self.calls.append((list(texts), input_type))
        return Embeddings([[float(len(t))] * self.dim for t in texts], tokens=len(texts) * 10)


def embedder(
    model: FakeModel, store: MemoryStore | None = None
) -> tuple[CachedEmbedder, list[float]]:
    sleeps: list[float] = []
    instance = CachedEmbedder(
        model, "fake-model", store or MemoryStore(), sleep=sleeps.append, dim=DIM
    )
    return instance, sleeps


def test_batches_respect_text_and_token_limits() -> None:
    assert [len(b) for b in batches(["x"] * (MAX_BATCH_TEXTS * 2 + 1))] == [
        MAX_BATCH_TEXTS,
        MAX_BATCH_TEXTS,
        1,
    ]
    big = "y" * (MAX_BATCH_TOKENS * 3 // 2)  # about half the token budget each
    assert [len(b) for b in batches([big, big, big])] == [2, 1]
    huge = "z" * (MAX_BATCH_TOKENS * 10)
    assert batches([huge, "a"]) == [[0], [1]]  # an oversized text still goes alone


def test_cache_hits_make_no_call_and_duplicates_are_embedded_once() -> None:
    model = FakeModel()
    store = MemoryStore()
    first, _ = embedder(model, store)
    vectors = first.embed(["a", "bb", "a"], "document")
    assert vectors == [[1.0] * DIM, [2.0] * DIM, [1.0] * DIM]
    assert model.calls == [(["a", "bb"], "document")]

    second, _ = embedder(model, store)
    assert second.embed(["bb", "a"], "document") == [[2.0] * DIM, [1.0] * DIM]
    assert len(model.calls) == 1
    assert second.stats.cached == 2

    second.embed(["a"], "query")  # same text, other side of the search: a new vector
    assert model.calls[-1] == (["a"], "query")


def test_cache_keys_depend_on_model_input_type_and_text() -> None:
    keys = {
        cache_key("m1", "document", "t"),
        cache_key("m2", "document", "t"),
        cache_key("m1", "query", "t"),
        cache_key("m1", "document", "u"),
    }
    assert len(keys) == 4


def test_rate_limits_are_retried_with_backoff() -> None:
    model = FakeModel(failures=2)
    instance, sleeps = embedder(model)
    assert instance.embed(["a"], "document") == [[1.0] * DIM]
    assert sleeps == [2.0, 4.0]
    assert instance.stats.retries == 2


def test_persistent_rate_limit_gives_up() -> None:
    instance, sleeps = embedder(FakeModel(failures=MAX_ATTEMPTS))
    with pytest.raises(TransientModelError):
        instance.embed(["a"], "document")
    assert len(sleeps) == MAX_ATTEMPTS - 1


def test_wrong_dimensions_are_rejected() -> None:
    instance, _ = embedder(FakeModel(dim=DIM + 1))
    with pytest.raises(ValueError, match="dimensions"):
        instance.embed(["a"], "document")


def test_each_batch_is_cached_as_soon_as_it_is_paid_for() -> None:
    class FailSecond(FakeModel):
        def __call__(self, texts: Sequence[str], input_type: InputType) -> Embeddings:
            if self.calls:
                raise ValueError("provider broke")
            return super().__call__(texts, input_type)

    store = MemoryStore()
    instance, _ = embedder(FailSecond(), store)
    with pytest.raises(ValueError, match="provider broke"):
        instance.embed([f"t{i}" for i in range(MAX_BATCH_TEXTS + 1)], "document")
    assert len(store.rows) == MAX_BATCH_TEXTS
