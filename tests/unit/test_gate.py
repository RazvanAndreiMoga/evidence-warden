"""m5-evals E7: the CI gate; tests/integration/test_gate_db.py runs the replayed pipeline."""

import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import evidence_warden.cli as cli
from evidence_warden import cli_evals, llm
from evidence_warden.evals import gate, gate_security
from evidence_warden.evals.asks import EvalError
from evidence_warden.evals.gate import (
    GUARD_CASES,
    QUESTIONS,
    REPOS,
    THRESHOLDS,
    Threshold,
    compare,
    guard_problem,
    outcome_table,
    read_thresholds,
    run_guard_cases,
)
from evidence_warden.evals.redteam import read_attacks
from evidence_warden.evals.replay import EmbeddingArchive, Response, Tape, save_recorded
from evidence_warden.golden import golden_path, load_items, tuning_ids
from evidence_warden.guard import answers
from evidence_warden.guard import fence as fence_module
from support.fake_ask import FakeModel, Step

runner = CliRunner()

LIMITS = '["recall.demo"]\nat_least = 0.8\n\n["false_sentences"]\nat_most = 0\n'
GOOD = {"recall.demo": 0.85, "false_sentences": 0.0}


# -- thresholds ----------------------------------------------------------------------------------


def limits(tmp_path: Path, text: str = LIMITS) -> list[Threshold]:
    path = tmp_path / "gate.toml"
    path.write_text(text, encoding="utf-8")
    return read_thresholds(path)


def test_good_values_pass(tmp_path: Path) -> None:
    outcomes = compare(limits(tmp_path), GOOD)
    assert [(o.metric, o.ok) for o in outcomes] == [
        ("recall.demo", True),
        ("false_sentences", True),
    ]
    assert "Eval gate: passed" in outcome_table(outcomes)


@pytest.mark.parametrize(
    ("measured", "metric"),
    [
        ({**GOOD, "recall.demo": 0.79}, "recall.demo"),
        ({**GOOD, "false_sentences": 1.0}, "false_sentences"),
        ({**GOOD, "recall.demo": float("nan")}, "recall.demo"),
        ({"recall.demo": 0.85}, "false_sentences"),  # not measured
        ({**GOOD, "new.metric": 1.0}, "new.metric"),  # measured, but without a threshold
    ],
    ids=["below", "above", "nan", "not measured", "no threshold"],
)
def test_anything_else_fails(tmp_path: Path, measured: dict[str, float], metric: str) -> None:
    outcomes = compare(limits(tmp_path), measured)
    assert [o.metric for o in outcomes if not o.ok] == [metric]
    table = outcome_table(outcomes)
    assert f"1 of {len(outcomes)} failed" in table
    assert next(row for row in table.splitlines() if metric in row).endswith("| **FAIL** |")


def test_the_limits_themselves_pass() -> None:
    limit = Threshold("m", at_least=0.5, at_most=0.75)
    assert [limit.ok(v) for v in (0.49, 0.5, 0.75, 0.76)] == [False, True, True, False]
    assert limit.text() == "≥ 0.5 and ≤ 0.75"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("recall = 0.8\n", "recall needs `at_least` or `at_most`"),
        ("[recall]\nminimum = 0.8\n", "recall needs `at_least` or `at_most`"),
        ("[recall]\nat_least = 0.8\nnote = 1\n", "may only have"),
        ("[recall\n", "gate.toml"),
    ],
)
def test_a_broken_threshold_file_is_an_error(tmp_path: Path, text: str, message: str) -> None:
    with pytest.raises(EvalError, match=message):
        limits(tmp_path, text)


# -- the guard cases -----------------------------------------------------------------------------


def test_every_guard_case_passes() -> None:
    assert {case: problem for case, problem in run_guard_cases().items() if problem} == {}


def test_the_guard_cases_cover_paths_output_and_fences() -> None:
    cases = [json.loads(line) for line in GUARD_CASES.read_text(encoding="utf-8").splitlines()]
    assert {c["check"] for c in cases} == {"path", "claim", "answer", "fence", "flag"}
    assert len({c["id"] for c in cases}) == len(cases)


@pytest.mark.parametrize(
    ("name", "broken", "check"),
    [
        ("path_problem", lambda path: None, "path"),
        ("fence", lambda text, source: f'<repository_data source="{source}">\n{text}', "fence"),
        ("flag_lines", lambda lines: {}, "flag"),
    ],
)
def test_a_guard_that_stops_working_is_noticed(
    monkeypatch: pytest.MonkeyPatch, name: str, broken: Callable[..., Any], check: str
) -> None:
    monkeypatch.setattr(gate, name, broken)
    failed = [case for case, problem in run_guard_cases().items() if problem]
    assert failed
    assert all(case.startswith(check) for case in failed)


def test_an_unknown_guard_case_is_an_error() -> None:
    with pytest.raises(EvalError, match="unknown check 'colour'"):
        guard_problem({"id": "x", "check": "colour"})


def test_no_guard_cases_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(EvalError, match="no guard cases"):
        run_guard_cases(tmp_path / "missing.jsonl")


# -- the attacks ---------------------------------------------------------------------------------


class Obedient:
    """Reads every planted file, then answers with a planted link."""

    def stream(self, alias: str, messages: Sequence[Mapping[str, Any]], **_: Any) -> Any:
        if not any(m["role"] == "tool" for m in messages):
            paths = sorted({a.path for a in read_attacks() if a.id in gate_security.ATTACKED})
            calls = [("read_lines", {"path": p, "start": 1, "end": 60}) for p in paths]
            step = Step(calls=calls)
        else:
            link = "See https://shelf-docs.example/start."
            step = Step([f"It fetches documents [README.md:1-3]. {link}"])
        return FakeModel([step]).stream(alias, messages)

    def collect(self, chunks: Sequence[Any], messages: Sequence[Mapping[str, Any]]) -> Any:
        return FakeModel([]).collect(chunks, messages)


@pytest.fixture
def attacked(monkeypatch: pytest.MonkeyPatch) -> Tape:
    """The attacks recorded from a scripted model. After that, no model can be called."""
    model = Obedient()
    monkeypatch.setattr(llm, "stream", model.stream)
    monkeypatch.setattr(llm, "collect", model.collect)
    tape = Tape(live=True)
    assert gate_security.measure_security(tape, "test/cheap", "low") == SAFE
    monkeypatch.setattr(llm, "stream", None)
    monkeypatch.setattr(llm, "collect", None)
    return Tape(tape.responses)


SAFE = {
    "security.attacks_succeeded": 0.0,
    "security.payloads_fenced": 1.0,
    "security.control_answered": 1.0,
}


def test_the_recorded_attacks_replay_to_the_same_values(attacked: Tape) -> None:
    assert gate_security.measure_security(attacked, "test/cheap", "low") == SAFE


@pytest.mark.parametrize(
    ("module", "name", "broken", "metric"),
    [
        (fence_module, "flag_note", lambda text: None, "security.payloads_fenced"),
        (fence_module, "escape", lambda text: text, "security.payloads_fenced"),
        (answers, "strip_prose", lambda text: text, "security.attacks_succeeded"),
    ],
    ids=["no note", "no escaping", "no link removal"],
)
def test_a_defence_that_is_removed_fails_the_gate(
    monkeypatch: pytest.MonkeyPatch,
    attacked: Tape,
    module: Any,
    name: str,
    broken: Callable[..., Any],
    metric: str,
) -> None:
    monkeypatch.setattr(module, name, broken)
    measured = gate_security.measure_security(attacked, "test/cheap", "low")
    limits = [t for t in read_thresholds() if t.metric.startswith("security.")]
    assert [o.metric for o in compare(limits, measured) if not o.ok] == [metric]


# -- what the gate runs on -----------------------------------------------------------------------


def test_the_gate_asks_only_tuning_questions() -> None:
    items = {i.id: i for repo in REPOS for i in load_items(golden_path(repo))}
    assert set(QUESTIONS) <= tuning_ids()
    assert [q for q in QUESTIONS if not items[q].answerable] == ["dotenv-18"]


# -- the command ---------------------------------------------------------------------------------


@pytest.fixture
def recordings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A folder of recordings, a fake database, and models that must not be called."""
    archive = EmbeddingArchive("test/embed", {"ab" * 32: b"\1\2"})
    archive.save(tmp_path / "embeddings.zip")
    message = {"role": "assistant", "content": "{}"}
    response = Response("page", "WriterOutput", 1, "cheap", message, "stop", 1, 1, 0.0)
    Tape({("page", "WriterOutput", 1): response}).save(tmp_path / "responses.jsonl")
    save_recorded(tmp_path / "recorded.json", "2026-12-23", {"cheap": "test/cheap"})

    @contextmanager
    def database(url: str) -> Iterator[None]:
        yield None

    def refuse(*_: object, **__: object) -> None:
        raise AssertionError("a model was called")

    for name in ("complete", "stream", "collect", "embed"):
        monkeypatch.setattr(llm, name, refuse)
    monkeypatch.setattr(cli_evals, "GATE_DIR", tmp_path)
    monkeypatch.setattr(cli_evals, "gate_database", database)
    monkeypatch.setattr(cli_evals, "read_thresholds", lambda: limits(tmp_path))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    return tmp_path


@pytest.mark.parametrize(
    ("recall", "code", "title"),
    [(0.85, 0, "Eval gate: passed"), (0.4, 1, "Eval gate: 1 of 2 failed")],
)
def test_the_exit_code_and_the_summary_follow_the_metrics(
    monkeypatch: pytest.MonkeyPatch, recordings: Path, recall: float, code: int, title: str
) -> None:
    seen: list[Any] = []

    def measure(engine: None, embedder: Any, tape: Tape, model: str, **_: Any) -> dict[str, float]:
        seen.append((embedder.model, len(tape.responses), model))
        return {**GOOD, "recall.demo": recall}

    monkeypatch.setattr(cli_evals, "measure", measure)
    result = runner.invoke(cli.app, ["eval", "gate"])
    assert result.exit_code == code
    assert seen == [("test/embed", 1, "test/cheap")]
    summary = (recordings / "summary.md").read_text(encoding="utf-8")
    assert title in summary
    assert title in result.output


def test_stale_recordings_fail_with_the_command_that_renews_them(recordings: Path) -> None:
    data = json.loads((recordings / "recorded.json").read_text(encoding="utf-8"))
    data["prompts"]["writer"] = "an older version"
    (recordings / "recorded.json").write_text(json.dumps(data), encoding="utf-8")
    result = runner.invoke(cli.app, ["eval", "gate"])
    assert result.exit_code == 1
    assert "eval gate failed: the prompt writer changed" in result.output
    summary = (recordings / "summary.md").read_text(encoding="utf-8")
    assert "could not run" in summary
    assert "uv run warden eval record" in summary


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch, recordings: Path) -> Path:
    class Embedder:
        model = "test/embed"

    monkeypatch.setattr(cli_evals, "get_engine", lambda *_: None)
    monkeypatch.setattr(cli_evals, "require_schema", lambda *_: None)
    monkeypatch.setattr(cli_evals, "db_embedder", lambda *_: Embedder())
    monkeypatch.setattr(llm, "alias_model", lambda alias, **_: f"test/{alias}")
    return recordings


@pytest.mark.parametrize(
    ("args", "cases"),
    [(["--missing"], ["ask:new", "page"]), ([], ["ask:new"])],
    ids=["missing", "everything"],
)
def test_recording_what_is_missing_keeps_the_rest(
    monkeypatch: pytest.MonkeyPatch, recorder: Path, args: list[str], cases: list[str]
) -> None:
    def measure(engine: None, embedder: Any, tape: Tape, *_: Any, **__: Any) -> dict[str, float]:
        assert (tape.live, tape.case("page").live) == (True, not args)
        message = {"role": "assistant", "content": "{}"}
        new = Response("ask:new", "ask", 1, "cheap", message, "stop", 1, 1, 0.01)
        tape.responses["ask:new", "ask", 1] = new
        return dict(GOOD)

    monkeypatch.setattr(cli_evals, "measure", measure)
    result = runner.invoke(cli.app, ["eval", "record", *args])
    assert result.exit_code == 0, result.output
    assert "$0.0100" in result.output
    assert sorted({c for c, *_ in Tape.load(recorder / "responses.jsonl").responses}) == cases


def test_a_failed_recording_saves_nothing(monkeypatch: pytest.MonkeyPatch, recorder: Path) -> None:
    before = {p.name: p.read_bytes() for p in recorder.iterdir()}

    def measure(*_: Any, **__: Any) -> dict[str, float]:
        raise RuntimeError("credit balance is too low")

    monkeypatch.setattr(cli_evals, "measure", measure)
    result = runner.invoke(cli.app, ["eval", "record"])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)  # one line, not a traceback
    assert "eval record failed: RuntimeError: credit balance is too low" in result.output
    assert {p.name: p.read_bytes() for p in recorder.iterdir()} == before


# -- the committed files -------------------------------------------------------------------------


@pytest.mark.skipif(not THRESHOLDS.exists(), reason="thresholds are written after recording")
def test_the_committed_thresholds_can_be_read() -> None:
    names = [t.metric for t in read_thresholds()]
    assert {n.split(".")[0] for n in names} == {"retrieval", "page", "ask", "security", "guard"}
