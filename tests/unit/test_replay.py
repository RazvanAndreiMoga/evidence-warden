"""m5-evals E6: recorded embeddings and model responses."""

import json
import math
import random
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from evidence_warden import llm
from evidence_warden.evals import replay
from evidence_warden.evals.replay import (
    RENEW,
    EmbeddingArchive,
    Response,
    StaleRecordingError,
    Tape,
    check_recorded,
    dequantise,
    prompt_versions,
    quantise,
    save_recorded,
)
from evidence_warden.index.embed import CachedEmbedder, MemoryStore
from evidence_warden.llm import Embeddings, InputType
from support.fake_llm import FakeStructured

DIM = 1024
SCHEMA = {"type": "json_schema", "json_schema": {"name": "WriterOutput", "schema": {}}}
ASK = [{"role": "user", "content": "Q"}]


def vectors(count: int, seed: int = 1) -> list[list[float]]:
    rng = random.Random(seed)  # noqa: S311 - test data
    return [[rng.gauss(0, 1 / 32) for _ in range(DIM)] for _ in range(count)]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    def dot(x: Sequence[float], y: Sequence[float]) -> float:
        return sum(i * j for i, j in zip(x, y, strict=True))

    return dot(a, b) / math.sqrt(dot(a, a) * dot(b, b))


def source(calls: list[list[str]]) -> CachedEmbedder:
    def embed(texts: Sequence[str], input_type: InputType) -> Embeddings:
        calls.append(list(texts))
        return Embeddings([vectors(1, seed=len(t))[0] for t in texts], 0)

    return CachedEmbedder(embed, "test/embed", MemoryStore())


# -- embeddings ----------------------------------------------------------------------------------


def test_a_rounded_embedding_keeps_its_similarities() -> None:
    query, *documents = vectors(12)
    for document in documents:
        exact = cosine(query, document)
        rounded = cosine(dequantise(quantise(query)), dequantise(quantise(document)))
        assert rounded == pytest.approx(exact, abs=0.002)


def test_rounding_twice_changes_nothing() -> None:
    once = quantise(vectors(1)[0])
    assert quantise(dequantise(once)) == once
    assert quantise([0.0, 0.0]) == b"\0\0"


def test_the_replay_gets_exactly_what_the_recording_run_got(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    archive = EmbeddingArchive("test/embed")
    recorder = archive.embedder(source(calls))
    recorded = recorder.embed(["a", "bb"], "document") + recorder.embed(["a"], "query")
    path = tmp_path / "gate" / "embeddings.zip"
    archive.save(path)

    loaded = EmbeddingArchive.load(path)
    assert (loaded.model, loaded.strict) == ("test/embed", True)
    replayed = loaded.embedder()
    assert replayed.embed(["a", "bb"], "document") + replayed.embed(["a"], "query") == recorded
    assert calls == [["a", "bb"], ["a"]]  # the replay asked no model


def test_the_same_embeddings_give_the_same_file(tmp_path: Path) -> None:
    texts = ["a", "bb", "ccc"]
    for name, order in (("one", texts), ("two", texts[::-1])):
        archive = EmbeddingArchive("test/embed")
        archive.embedder(source([])).embed(order, "document")
        archive.save(tmp_path / name)
    assert (tmp_path / "one").read_bytes() == (tmp_path / "two").read_bytes()


def test_a_text_without_a_recorded_embedding_is_stale(tmp_path: Path) -> None:
    archive = EmbeddingArchive("test/embed")
    archive.embedder(source([])).embed(["a"], "document")
    archive.save(tmp_path / "e.zip")
    replayed = EmbeddingArchive.load(tmp_path / "e.zip").embedder()
    with pytest.raises(StaleRecordingError) as error:
        replayed.embed(["a", "a new chunk"], "document")
    assert "1 of 2 chunks or queries have no recorded embedding" in str(error.value)
    assert RENEW in str(error.value)


def test_missing_recordings_say_how_to_make_them(tmp_path: Path) -> None:
    for load in (EmbeddingArchive.load, Tape.load, check_recorded):
        with pytest.raises(StaleRecordingError, match="warden eval record"):
            load(tmp_path / "missing")


# -- responses -----------------------------------------------------------------------------------


@pytest.fixture
def no_models(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: object, **__: object) -> None:
        raise AssertionError("a model was called")

    for name in ("complete", "stream", "collect", "embed"):
        monkeypatch.setattr(llm, name, refuse)


def record(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """Two cases: `page` makes two structured calls, `ask:q1` calls a tool and then answers."""
    monkeypatch.setattr(llm, "complete", FakeStructured(lambda n, _: json.dumps({"call": n})))
    tool_call = {
        "id": "toolu_provider_id",
        "type": "function",
        "function": {"name": "search_code", "arguments": '{"query": "x"}'},
    }
    messages: list[dict[str, Any]] = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [tool_call],
            "thinking_blocks": [{"type": "thinking", "thinking": "", "signature": "s"}],
            "provider_specific_fields": {"x": 1},
        },
        {"role": "assistant", "content": "It sets a value [src/a.py:1-2]."},
    ]
    script = iter(messages)

    def collect(chunks: Sequence[Any], sent: Sequence[Mapping[str, Any]]) -> llm.Collected:
        message = next(script)
        response = Response("", "", 0, "", message, "stop", 1000, 50, 0.002).build()
        return llm.Collected(response, "test/cheap", 0)

    monkeypatch.setattr(llm, "stream", lambda *_, **__: iter([SimpleNamespace(choices=[])]))
    monkeypatch.setattr(llm, "collect", collect)

    tape = Tape(live=True)
    page, ask = tape.case("page"), tape.case("ask:q1")
    for _ in range(2):
        page.complete("cheap", ASK, response_format=SCHEMA)
        ask.collect(list(ask.stream("cheap", ASK)), ASK)
    tape.save(path)


def test_responses_are_replayed_by_case_and_number(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "responses.jsonl"
    record(monkeypatch, path)
    tape = Tape.load(path)
    for name in ("complete", "stream", "collect"):
        monkeypatch.setattr(llm, name, None)  # calling it would fail

    # The two cases don't depend on each other's order.
    ask = tape.case("ask:q1")
    first = ask.collect(list(ask.stream("cheap", ASK)), ASK)
    chunks = list(ask.stream("cheap", ASK))
    second = ask.collect(chunks, ASK)
    assert first.response.choices[0].message.tool_calls[0].function.name == "search_code"
    assert chunks[0].choices[0].delta.content == "It sets a value [src/a.py:1-2]."
    assert second.response.choices[0].message.content == "It sets a value [src/a.py:1-2]."
    assert second.model == "test/cheap"

    page = tape.case("page")
    replies = [page.complete("cheap", ASK, response_format=SCHEMA) for _ in range(2)]
    assert [r.choices[0].message.content for r in replies] == ['{"call": 1}', '{"call": 2}']
    assert replies[0].usage.prompt_tokens == 100
    assert replies[0]._hidden_params["response_cost"] == 0.01


def test_a_recording_leaves_out_what_is_never_read_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "responses.jsonl"
    record(monkeypatch, path)
    text = path.read_text(encoding="utf-8")
    assert '"id": "call_1_1"' in text
    assert "toolu_" not in text
    assert "thinking_blocks" not in text
    assert "provider_specific_fields" not in text


@pytest.mark.usefixtures("no_models")
def test_a_call_that_was_not_recorded_is_stale() -> None:
    message = {"role": "assistant", "content": "{}"}
    only = Response("page", "WriterOutput", 1, "cheap", message, "stop", 1, 1, 0.0)
    case = Tape({("page", "WriterOutput", 1): only}).case("page")
    case.complete("cheap", ASK, response_format=SCHEMA)
    with pytest.raises(StaleRecordingError) as error:
        case.complete("cheap", ASK, response_format=SCHEMA)
    assert "page: WriterOutput call 2 has no recorded response" in str(error.value)
    with pytest.raises(StaleRecordingError, match="ask call 1"):
        case.stream("cheap", ASK)


def test_a_live_tape_replays_the_cases_it_keeps(monkeypatch: pytest.MonkeyPatch) -> None:
    message = {"role": "assistant", "content": "{}"}
    old = Response("page", "WriterOutput", 1, "cheap", message, "stop", 1, 1, 0.0)
    tape = Tape({("page", "WriterOutput", 1): old}, live=True, kept=frozenset({"page"}))
    model = FakeStructured(lambda n, _: json.dumps({"call": n}))
    monkeypatch.setattr(llm, "complete", model)
    schema = {"json_schema": {"name": "WriterOutput"}}
    kept = tape.case("page").complete("cheap", ASK, response_format=schema)
    assert (kept.choices[0].message.content, len(model.calls)) == ("{}", 0)
    new = tape.case("attack:x").complete("cheap", ASK, response_format=schema)
    assert (new.choices[0].message.content, len(model.calls)) == ('{"call": 1}', 1)
    assert sorted(case for case, *_ in tape.responses) == ["attack:x", "page"]


# -- prompts -------------------------------------------------------------------------------------


def test_a_changed_prompt_is_stale(tmp_path: Path) -> None:
    path = tmp_path / "recorded.json"
    save_recorded(path, "2026-12-23", {"cheap": "test/cheap", "embed": "test/embed"})
    assert check_recorded(path) == {"cheap": "test/cheap", "embed": "test/embed"}

    now = prompt_versions() | {"asker": "changed"}
    with pytest.raises(StaleRecordingError) as error:
        check_recorded(path, lambda: now)
    assert "the prompt asker changed after the responses were recorded" in str(error.value)
    assert RENEW in str(error.value)


def test_every_recorded_role_has_its_prompt_watched() -> None:
    assert {"writer", "verifier", "rewriter", "asker", "tools"} == set(replay.PROMPTS)
