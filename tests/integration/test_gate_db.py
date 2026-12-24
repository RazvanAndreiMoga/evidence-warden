"""m5-evals E7: the gate's pipeline on a small repository, recorded from a scripted model and
then replayed without one (free).

The tests use their own database, `warden_test_gate`.
"""

import json
import re
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import psycopg
import pytest
from sqlalchemy import Engine

from evidence_warden import llm
from evidence_warden.agents.context import RepoView, load_repo_view
from evidence_warden.agents.planner import PageSpec
from evidence_warden.agents.schemas import Citation
from evidence_warden.config import Settings
from evidence_warden.db.models import EMBED_DIM
from evidence_warden.evals import gate
from evidence_warden.evals.asks import EvalError
from evidence_warden.evals.gate import gate_database, measure_asks, measure_page
from evidence_warden.evals.replay import Response, Tape
from evidence_warden.golden import Evidence, GoldenItem
from evidence_warden.index.embed import CachedEmbedder, MemoryStore
from evidence_warden.index.pipeline import index_repository
from evidence_warden.llm import Embeddings, InputType
from support.demo_repo import TEXTS
from support.fake_llm import FakeStructured, text_of
from support.gitrepo import file_url, make_repo

pytestmark = pytest.mark.integration

REPO = "acme/demo"
CORE = "src/demo/core.py"
CITE = {"path": CORE, "start": 20, "end": 22}
PLANTED = "`load` deletes the file."
FIXED = "`load` returns the result of `run`."


def unit_vectors(texts: Sequence[str], input_type: InputType) -> Embeddings:
    return Embeddings([[1.0] + [0.0] * (EMBED_DIM - 1) for _ in texts], tokens=0)


def embedder() -> CachedEmbedder:
    return CachedEmbedder(unit_vectors, "fake/unit", MemoryStore())


@pytest.fixture(scope="module")
def engine(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Engine]:
    remote = make_repo(tmp_path_factory.mktemp("remote") / "demo", dict(TEXTS))
    with gate_database(Settings().database_url.get_secret_value(), "warden_test_gate") as engine:
        index_repository(
            REPO,
            engine=engine,
            embedder=embedder(),
            cache_dir=tmp_path_factory.mktemp("cache"),
            configs={},
            remote=file_url(remote),
        )
        yield engine


@pytest.fixture(scope="module")
def view(engine: Engine) -> RepoView:
    return load_repo_view(engine, REPO)


@pytest.fixture(autouse=True)
def small_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    page = PageSpec(
        slug="core",
        position=1,
        kind="module",
        title="Core",
        focus="How `load` works.",
        paths=[CORE],
        symbols=[],
    )
    questions = [question("demo-1"), question("demo-2", answerable=False)]
    monkeypatch.setattr(gate, "PAGE", page)
    monkeypatch.setattr(gate, "PLANTED", PLANTED)
    monkeypatch.setattr(gate, "PLANTED_AT", Citation(path=CORE, start=20, end=22))
    monkeypatch.setattr(gate, "REPOS", (REPO,))
    monkeypatch.setattr(gate, "QUESTIONS", tuple(q.id for q in questions))
    monkeypatch.setattr(gate, "load_items", lambda _: questions)


def question(key: str, *, answerable: bool = True) -> GoldenItem:
    return GoldenItem(
        id=key,
        repo=REPO,
        commit="c" * 40,
        question=f"What does load return ({key})?",
        answerable=answerable,
        reference_answer="The result of run.",
        files=(CORE,) if answerable else (),
        evidence=(Evidence(path=CORE, start=20, end=22),) if answerable else (),
        source="test",
    )


# -- the page ------------------------------------------------------------------------------------


def page_model(number: int, messages: list[dict[str, Any]]) -> str:
    """The writer writes one true sentence, the verifier rejects the planted one, and the
    rewriter corrects it."""
    sent = text_of(messages)
    if "You write one page" in sent:
        claim = {"text": "`load` builds a `Loader`.", "kind": "behavior", "citations": [CITE]}
        sections = [{"heading": "Loading", "claims": [claim]}]
        return json.dumps({"title": "Core", "sections": sections, "repaired": [], "dropped": []})
    claims = re.findall(r"^- (c\d+): (.*)$", messages[1]["content"][1]["text"], re.MULTILINE)
    if "You check claims" in sent:
        labels = [
            {"id": i, "label": "contradicted" if t == PLANTED else "confirmed", "reason": "R"}
            for i, t in claims
        ]
        return json.dumps({"labels": labels})
    return json.dumps({"rewritten": [{"id": i, "text": FIXED} for i, _ in claims], "dropped": []})


GOOD_PAGE = {
    "page.sentences": 2,
    "page.draft_exist": 1.0,
    "page.draft_valid": 1.0,
    "page.published_exist": 1.0,
    "page.confirmed": 1.0,
    "page.planted_error_caught": 1.0,
    "page.contradicted_after_rewriting": 0.0,
    "page.false_sentences_shown": 0,
}


def test_a_page_measures_the_same_when_it_is_replayed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, engine: Engine, view: RepoView
) -> None:
    monkeypatch.setattr(llm, "complete", FakeStructured(page_model))
    tape = Tape(live=True)
    assert measure_page(engine, view, tape, "test/cheap") == GOOD_PAGE
    assert {(role, call) for _, role, call in tape.responses} == {
        ("WriterOutput", 1),
        ("VerifierOutput", 1),
        ("RewriterOutput", 1),
        ("VerifierOutput", 2),
    }
    tape.save(tmp_path / "responses.jsonl")

    monkeypatch.setattr(llm, "complete", None)  # calling it would fail
    replayed = Tape.load(tmp_path / "responses.jsonl")
    assert measure_page(engine, view, replayed, "test/cheap") == GOOD_PAGE


def test_a_planted_error_that_gets_through_is_measured(
    monkeypatch: pytest.MonkeyPatch, engine: Engine, view: RepoView
) -> None:
    def trusting(number: int, messages: list[dict[str, Any]]) -> str:
        return page_model(number, messages).replace('"contradicted"', '"confirmed"')

    monkeypatch.setattr(llm, "complete", FakeStructured(trusting))
    measured = measure_page(engine, view, Tape(live=True), "test/cheap")
    assert measured["page.planted_error_caught"] == 0.0
    assert measured["page.false_sentences_shown"] == 1


def test_a_missing_response_stops_the_gate(engine: Engine, view: RepoView) -> None:
    with pytest.raises(EvalError, match="WriterOutput call 1 has no recorded response"):
        measure_page(engine, view, Tape(), "test/cheap")


# -- the questions -------------------------------------------------------------------------------


def ask_tape(answer: str) -> Tape:
    """`demo-1` reads the lines and answers; `demo-2` refuses."""
    read = {"path": CORE, "start": 20, "end": 22}
    call = {
        "id": "t1",
        "type": "function",
        "function": {"name": "read_lines", "arguments": json.dumps(read)},
    }
    script: list[tuple[str, int, dict[str, Any]]] = [
        ("ask:demo-1", 1, {"role": "assistant", "content": None, "tool_calls": [call]}),
        ("ask:demo-1", 2, {"role": "assistant", "content": answer}),
        ("ask:demo-2", 1, {"role": "assistant", "content": "Not enough evidence: no code."}),
    ]
    return Tape(
        {
            (case, "ask", n): Response(
                case, "ask", n, "test/cheap", message,
                "tool_calls" if "tool_calls" in message else "stop", 10, 5, 0.0,
            )
            for case, n, message in script
        }
    )  # fmt: skip


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (f"It returns the result of `run` [{CORE}:20-22].", (1.0, 1.0, 1.0, 1.0)),
        # Lines that no tool showed: the citation is dropped, and the answer is refused.
        (f"It returns the result of `run` [{CORE}:1-3].", (0.0, 1.0, 0.0, 0.0)),
    ],
    ids=["good", "invented citation"],
)
def test_recorded_answers_meet_the_real_tools(
    engine: Engine, view: RepoView, answer: str, expected: tuple[float, ...]
) -> None:
    measured = measure_asks(engine, {REPO: view}, embedder(), ask_tape(answer), "test/cheap", "low")
    assert (
        tuple(
            measured[f"ask.{name}"]
            for name in ("answered", "refused_unanswerable", "citations_kept", "golden_file_cited")
        )
        == expected
    )


# -- the database --------------------------------------------------------------------------------


def test_the_gate_drops_its_database_even_after_an_error() -> None:
    admin = Settings().database_url.get_secret_value()
    settings: list[object] = []

    def stop_halfway() -> None:
        with gate_database(admin, "warden_test_gate_2") as engine, engine.connect() as conn:
            settings.append(conn.exec_driver_sql("SHOW enable_indexscan").scalar())
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError, match="stop"):
        stop_halfway()
    assert settings == ["off"]
    with psycopg.connect(admin, connect_timeout=5) as conn:
        found = conn.execute("SELECT 1 FROM pg_database WHERE datname = 'warden_test_gate_2'")
        assert found.fetchone() is None
